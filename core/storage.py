"""Repository layer over core/db.py (works identically on MySQL and SQLite).

  * config      app_config rows (search / filters / candidate / skills), seeded with neutral defaults
  * resumes     uploaded PDFs on disk + parsed fields (never BLOBs)
  * jobs        every evaluated job (NEW = relevant, FILTERED = remembered noise),
                paginated/filtered UI queries, apply-status updates (Step 2 compatible)
  * scrape_runs one row per scrape with params and saved/filtered counts
  * SeenCache   one query at scrape start -> in-memory sets (no per-card DB lookups)
  * Excel       single "Jobs" sheet, to a file (CLI) or bytes (UI download)
  * hiring_posts LinkedIn hiring posts with separated contacts (NEW / CONTACTED / SKIPPED / FILTERED),
                SeenPosts cache, filtered queries, KPIs, agent-ready "Hiring_Posts" Excel + JSON export

Functions take a core.db.Database (pure Python: sqlite3 / PyMySQL) as first argument, named
`engine`, or `conn` where older callers (e.g. apply/assistant.py) pass it positionally.
"""

import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from core import db
from core.db import JOB_COLUMNS, JOB_LENGTHS, POST_COLUMNS, POST_LENGTHS
from core.resume_parser import rounded_experience
from core.matcher import (DEFAULT_IGNORED_GOOGLE_BOARDS, DEFAULT_OFF_STACK_KEYWORDS, DEFAULT_SKILLS,
                          DEFAULT_SKIP_TITLE_KEYWORDS, DEFAULT_STACK_TITLE_KEYWORDS, OFF_STACK_ADDED_V2, MatchRules,
                          extract_salary_info, is_relevant)

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
XLSX_PATH = OUTPUT_DIR / "jobs.xlsx"
PROFILE_FILE = BASE_DIR / "profile.json"     # optional, git-ignored (copy of profile.example.json)
DEFAULT_RESUME = None                        # a fresh install starts with 0 resumes: upload yours in the UI

STARTER_SEARCH = {
    "queries": [],                     # filled from your resume (job titles it suggests)
    "total_jobs": 50,
    "freshness_days": 1,
    "max_experience_years": 2,
    "location": "India",
    "sources": ["linkedin", "naukri", "google"],
    "allow_intern": False,
    "strict_experience": False,        # True: hide jobs that don't state their experience requirement
    "min_salary": 0,                   # Expected minimum CTC in LPA (0 = Any)
    "search_mode": "resume",           # "resume" (skills match) | "basic" (role + exp + location + salary)
}

APPLY_STATUSES = ("NEW", "APPLIED", "SKIPPED", "FAILED", "FILTERED")
BEST_FITS = ("STRONG_MATCH", "GOOD_MATCH")
ACTIONABLE_DECISIONS = ("SCRAPE_ELIGIBLE", "REVIEW_UNKNOWN")
PAGE_SIZE = 20

JOB_FIELDS = [
    "source", "title", "company", "location", "job_url", "search_query",
    "experience_decision", "experience_evidence", "resume_fit", "match_score",
    "matched_skills", "description", "posted_text", "apply_type", "apply_status", "run_id",
    "pipeline_stage", "salary_text",
]
_LIST_COLUMNS = ", ".join(c for c in JOB_COLUMNS if c not in ("description", "experience_evidence"))
_RESUME_LIST_COLUMNS = ("id, filename, file_path, skills_json, experience_years, contact_json, is_active, "
                        "uploaded_at")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ============================================================
# KEYS
# ============================================================

def _norm(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


# Query parameters that identify a job (e.g. company career pages using ?gh_jid=123).
_ID_PARAMS = {"gh_jid", "currentjobid", "jobid", "job_id", "id"}


def normalize_url(url):
    """Lower-case, drop fragment, tracking params and trailing slash; keep job-id params."""
    url = (url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    if not parts.scheme:
        return url.rstrip("/").lower()
    kept = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() in _ID_PARAMS]
    path = parts.path.rstrip("/")
    query = ("?" + urlencode(sorted(kept))) if kept else ""
    return f"{parts.scheme}://{parts.netloc}{path}{query}".lower()


def make_job_key(job):
    """Unique key: explicit job_key, else normalized job URL, else sha1(company|title|location)."""
    if job.get("job_key"):
        return job["job_key"]
    url = normalize_url(job.get("job_url"))
    if url:
        return url
    raw = "|".join(_norm(job.get(k)) for k in ("company", "title", "location"))
    return "hash:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


# ============================================================
# CONNECT + SEED
# ============================================================

def connect(db_url=None, seed=True):
    """Schema-ready engine (MySQL if configured, else SQLite output/jobs.db), seeded on first use."""
    engine = db.get_engine(db_url)
    if seed:
        seed_defaults(engine)
    return engine


def _load_profile():
    if PROFILE_FILE.exists():
        return json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
    return {}


def _default_qa_rules():
    example = BASE_DIR / "profile.example.json"
    if example.exists():
        try:
            return json.loads(example.read_text(encoding="utf-8")).get("qa_rules", [])
        except Exception:  # noqa: BLE001
            pass
    return []


def default_config(profile=None):
    """Initial app_config values: neutral starter search + built-in filters and starter skills.

    A local profile.json (optional, git-ignored) may override the search defaults.
    """
    profile = profile if profile is not None else _load_profile()
    search = {key: profile.get("search", {}).get(key, value) for key, value in STARTER_SEARCH.items()}
    search["sources"] = [s for s in search["sources"] if s in STARTER_SEARCH["sources"]] or STARTER_SEARCH["sources"]
    return {
        "search": search,
        "filters": {
            "skip_title_keywords": list(DEFAULT_SKIP_TITLE_KEYWORDS),
            "off_stack_keywords": list(DEFAULT_OFF_STACK_KEYWORDS),
            "stack_title_keywords": list(DEFAULT_STACK_TITLE_KEYWORDS),
            "ignored_google_boards": list(DEFAULT_IGNORED_GOOGLE_BOARDS),
            "version": FILTERS_VERSION,
        },
        "candidate": {**profile.get("personal", {}), **profile.get("answers", {})},
        "qa_rules": list(profile.get("qa_rules") or _default_qa_rules()),
        "notifications": {
            "desktop_strong_match": True,
            "desktop_reminders": True,
            "telegram_on_run_end": True,
            "min_alert_score": 80,
            "webhook_url": "",
            "telegram_bot_token": "",
            "telegram_chat_id": "",
        },
        "skills": [],                  # empty until a resume is uploaded (no made-up starter skills)
    }


FILTERS_VERSION = 2


def _upgrade_filters(engine):
    """Once per new filter release: add newly shipped off-stack keywords to an existing install's
    stored filters (a keyword the user removes afterwards stays removed)."""
    filters = get_config(engine, "filters", {}) or {}
    if filters.get("version", 1) >= FILTERS_VERSION:
        return
    stored = filters.get("off_stack_keywords")
    if stored is not None:
        present = {k.strip().lower() for k in stored}
        filters["off_stack_keywords"] = stored + [k for k in OFF_STACK_ADDED_V2 if k not in present]
    filters["version"] = FILTERS_VERSION
    set_config(engine, "filters", filters)


def seed_defaults(engine, resume_path=DEFAULT_RESUME, seed_profile=True):
    """Fill missing app_config keys (never overwrites). Optionally seed a resume PDF if none exists."""
    existing = set(get_all_config(engine))
    cfg = default_config() if seed_profile else default_config(profile={})
    for key, value in cfg.items():
        if key not in existing:
            set_config(engine, key, value)
    _upgrade_filters(engine)
    has_resume = engine.scalar("SELECT COUNT(*) FROM resumes")
    if not has_resume and resume_path and Path(resume_path).exists():
        from core.resume_parser import parse_resume
        parsed = parse_resume(resume_path)
        add_resume(engine, Path(resume_path).name, resume_path, parsed, activate=True, apply_skills=False)


# ============================================================
# CONFIG
# ============================================================

def get_all_config(engine):
    rows = engine.fetchall("SELECT config_key, value_json FROM app_config")
    return {row["config_key"]: json.loads(row["value_json"]) for row in rows}


def get_config(engine, key, default=None):
    value = engine.scalar("SELECT value_json FROM app_config WHERE config_key = ?", (key,))
    return json.loads(value) if value is not None else default


def set_config(engine, key, value):
    payload, now = json.dumps(value, ensure_ascii=False), _now()
    with engine.transaction() as tx:
        updated = tx.execute("UPDATE app_config SET value_json = ?, updated_at = ? WHERE config_key = ?",
                             (payload, now, key)).rowcount
        if updated == 0 and tx.scalar("SELECT COUNT(*) FROM app_config WHERE config_key = ?", (key,)) == 0:
            tx.execute("INSERT INTO app_config (config_key, value_json, updated_at) VALUES (?, ?, ?)",
                       (key, payload, now))
    return value


def load_rules(engine, allow_intern=None):
    """MatchRules built from the stored filters + skills config."""
    search = get_config(engine, "search", {})
    intern = search.get("allow_intern", False) if allow_intern is None else allow_intern
    return MatchRules.from_config(get_config(engine, "filters", {}), get_config(engine, "skills"), intern,
                                  search.get("queries"))


# ============================================================
# RESUMES
# ============================================================

def _resume_dict(row):
    item = dict(row)
    item["skills"] = json.loads(item.pop("skills_json") or "[]")
    item["contact"] = json.loads(item.pop("contact_json") or "{}")
    item["is_active"] = bool(item["is_active"])
    return item


def add_resume(engine, filename, file_path, parsed, activate=True, apply_skills=True):
    """Store a parsed resume (path only). Optionally make it active and use its skills for scoring."""
    with engine.transaction() as tx:
        if activate:
            tx.execute("UPDATE resumes SET is_active = 0")
        cursor = tx.execute(
            "INSERT INTO resumes (filename, file_path, raw_text, skills_json, experience_years, contact_json, "
            "is_active, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (filename, str(file_path), parsed.get("raw_text", ""),
             json.dumps(parsed.get("skills", []), ensure_ascii=False), parsed.get("experience_years"),
             json.dumps(parsed.get("contact", {}), ensure_ascii=False), 1 if activate else 0, _now()))
        resume_id = cursor.lastrowid
    if activate and apply_skills and parsed.get("skills"):
        set_config(engine, "skills", parsed["skills"])
    return resume_id


def list_resumes(engine):
    rows = engine.fetchall(f"SELECT {_RESUME_LIST_COLUMNS} FROM resumes ORDER BY id DESC")
    return [_resume_dict(row) for row in rows]


def get_resume(engine, resume_id):
    row = engine.fetchone("SELECT * FROM resumes WHERE id = ?", (resume_id,))
    return _resume_dict(row) if row else None


def active_resume(engine):
    row = engine.fetchone("SELECT * FROM resumes WHERE is_active = 1 ORDER BY id DESC LIMIT 1")
    return _resume_dict(row) if row else None


def activate_resume(engine, resume_id, apply_skills=True):
    resume = get_resume(engine, resume_id)
    if not resume:
        return None
    with engine.transaction() as tx:
        tx.execute("UPDATE resumes SET is_active = 0")
        tx.execute("UPDATE resumes SET is_active = 1 WHERE id = ?", (resume_id,))
    if apply_skills and resume["skills"]:
        set_config(engine, "skills", resume["skills"])
    return get_resume(engine, resume_id)


SENIORITY_KEYWORDS = ("senior", "sr", "lead")


def configure_from_resume(engine, skills=None, queries=None, experience_years=None):
    """Point search settings at a resume: skills, target titles, max experience and seniority filter.

    Returns what changed, e.g. {"skills": 12, "queries": [...], "max_experience_years": 6,
    "seniority": "allowed"}.
    """
    changes = {}
    if skills:
        set_config(engine, "skills", skills)
        changes["skills"] = len(skills)
    search = get_config(engine, "search", {}) or {}
    if queries:
        search["queries"] = list(queries)
        changes["queries"] = list(queries)
    if isinstance(experience_years, (int, float)) and experience_years >= 0:
        years = rounded_experience(experience_years)
        search["max_experience_years"] = years
        changes["max_experience_years"] = years
        filters = get_config(engine, "filters", {}) or {}
        stored = filters.get("skip_title_keywords")
        skip = list(DEFAULT_SKIP_TITLE_KEYWORDS if stored is None else stored)
        if years >= 4:
            new_skip = [k for k in skip if k.strip().lower() not in SENIORITY_KEYWORDS]
            changes["seniority"] = "allowed"
        else:
            present = {k.strip().lower() for k in skip}
            new_skip = skip + [k for k in SENIORITY_KEYWORDS if k not in present]
            changes["seniority"] = "skipped"
        if new_skip != skip or stored is None:
            filters["skip_title_keywords"] = new_skip
            set_config(engine, "filters", filters)
    if "queries" in changes or "max_experience_years" in changes:
        set_config(engine, "search", search)
    return changes


# ============================================================
# SEEN CACHE (one query per scrape run)
# ============================================================

_FUZZY_EXP_RE = re.compile(r"\(\s*\d+\s*[-–to]*\s*\d*\s*\+?\s*(?:yrs?|years?)\s*\)|\[\s*\d+[^\]]*\]", re.I)
_FUZZY_LOC_RE = re.compile(r"\s[-–|@]\s*(?:remote|hybrid|wfh|india|pune|bengaluru|bangalore|mumbai|hyderabad|chennai|delhi|noida|gurgaon)\b.*$", re.I)
_COMPANY_SUFFIX_RE = re.compile(r"\b(?:pvt\.?|private|ltd\.?|limited|inc\.?|llc|corp\.?|llp|co\.?|technologies|solutions|services|systems|india)\b", re.I)


def fuzzy_title(text):
    t = _FUZZY_EXP_RE.sub(" ", text or "")
    t = _FUZZY_LOC_RE.sub("", t)
    t = re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
    return t


def fuzzy_company(text):
    c = _COMPANY_SUFFIX_RE.sub(" ", text or "")
    c = re.sub(r"[^a-z0-9]+", " ", c.lower()).strip()
    return c


class SeenCache:
    """In-memory sets of stored job keys, exact (title, company), and fuzzy cross-board pairs.

    Loaded with ONE query at the start of a scrape; scrapers check it instead of
    querying the DB per card, and add() keeps it current as jobs are saved.
    """

    def __init__(self, keys=(), pairs=()):
        self.keys = set(keys)
        self.pairs = set()
        self.fuzzy_pairs = set()
        for t, c in pairs:
            nt, nc = _norm(t), _norm(c)
            if nt and nc:
                self.pairs.add((nt, nc))
            ft, fc = fuzzy_title(t), fuzzy_company(c)
            if len(ft) >= 4 and len(fc) >= 3:
                self.fuzzy_pairs.add((ft, fc))

    @classmethod
    def load(cls, engine):
        rows = engine.fetchall("SELECT job_key, title, company FROM jobs")
        return cls((r["job_key"] for r in rows), ((r["title"], r["company"]) for r in rows))

    def has_key(self, key):
        return key in self.keys

    def has_url(self, url):
        return bool(url) and normalize_url(url) in self.keys

    def has_title_company(self, title, company):
        if not (title and company):
            return False
        if (_norm(title), _norm(company)) in self.pairs:
            return True
        ft, fc = fuzzy_title(title), fuzzy_company(company)
        return len(ft) >= 4 and len(fc) >= 3 and (ft, fc) in self.fuzzy_pairs

    def seen(self, job_url=None, title=None, company=None, key=None):
        return ((key is not None and self.has_key(key)) or self.has_url(job_url)
                or self.has_title_company(title, company))

    def add(self, job):
        self.keys.add(make_job_key(job))
        t, c = job.get("title"), job.get("company")
        if t and c:
            self.pairs.add((_norm(t), _norm(c)))
            ft, fc = fuzzy_title(t), fuzzy_company(c)
            if len(ft) >= 4 and len(fc) >= 3:
                self.fuzzy_pairs.add((ft, fc))

    def __len__(self):
        return len(self.keys)


# ============================================================
# JOB WRITES
# ============================================================

def save_job(conn, job):
    """Insert a job if new. Returns True if inserted, False if it already existed.

    Never overwrites an existing row (so apply_status set by the user survives re-scrapes).
    """
    engine = conn
    record = {field: job.get(field) for field in JOB_FIELDS}
    record["match_score"] = int(record.get("match_score") or 0)
    record["apply_status"] = record.get("apply_status") or "NEW"
    record["pipeline_stage"] = record.get("pipeline_stage") or (
        "APPLIED" if record["apply_status"] == "APPLIED" else "DISCOVERED"
    )
    record["job_key"] = make_job_key(job)[:JOB_LENGTHS["job_key"]]
    record["scraped_at"] = job.get("scraped_at") or _now()
    record["scraped_date"] = job.get("scraped_date") or record["scraped_at"][:10]
    for column in ("title", "company", "location", "search_query", "posted_text", "apply_type",
                   "pipeline_stage", "salary_text"):
        if record.get(column):
            record[column] = str(record[column])[:JOB_LENGTHS[column]]
    record["title"] = record.get("title") or ""
    record["source"] = record.get("source") or ""
    columns = list(record)
    statement = (f"{engine.insert_ignore} INTO jobs ({', '.join(columns)}) "
                 f"VALUES ({', '.join('?' for _ in columns)})")
    rowcount, _ = engine.execute(statement, [record[c] for c in columns])
    return rowcount == 1


def save_evaluated(conn, job, strict=False):
    """Store an evaluated job as NEW (relevant) or FILTERED (kept only as memory).

    Returns True only for a newly inserted relevant job: that is what counts toward --total.
    strict=True: jobs that don't state their experience requirement are FILTERED too.
    """
    relevant = is_relevant(job, strict)
    job["apply_status"] = "NEW" if relevant else "FILTERED"
    return save_job(conn, job) and relevant


def key_exists(conn, job_key):
    return conn.fetchone("SELECT id FROM jobs WHERE job_key = ? LIMIT 1", (job_key,)) is not None


def job_exists(conn, job_url=None, title=None, company=None):
    """True if the job is stored (by URL, or title + company). Prefer SeenCache in scrapers."""
    if job_url and key_exists(conn, normalize_url(job_url)):
        return True
    if title and company:
        return conn.fetchone("SELECT id FROM jobs WHERE LOWER(TRIM(title)) = ? AND LOWER(TRIM(company)) = ? "
                             "LIMIT 1", (_norm(title), _norm(company))) is not None
    return False


def _update(engine, table, row_id, values):
    """UPDATE <table> SET <values> WHERE id = row_id (column names come from code, never from users)."""
    if not values:
        return
    assignments = ", ".join(f"{column} = ?" for column in values)
    engine.execute(f"UPDATE {table} SET {assignments} WHERE id = ?", [*values.values(), row_id])


def set_apply_status(conn, job_id, status, notes=None):
    """Record an application outcome (APPLIED / SKIPPED / FAILED / NEW / FILTERED)."""
    if status not in APPLY_STATUSES:
        raise ValueError(f"Unknown apply status: {status}")
    values = {"apply_status": status, "notes": notes}
    if status == "APPLIED":
        values["applied_at"] = _now()
        values["pipeline_stage"] = "APPLIED"
        values["stage_updated_at"] = _now()
    elif status == "NEW":
        values["pipeline_stage"] = "DISCOVERED"
        values["stage_updated_at"] = _now()
    _update(conn, "jobs", job_id, values)


def update_job(engine, job_id, apply_status=None, notes=None):
    """UI edit: change status and/or notes (notes kept when not given)."""
    values = {}
    if apply_status is not None:
        if apply_status not in APPLY_STATUSES:
            raise ValueError(f"Unknown apply status: {apply_status}")
        values["apply_status"] = apply_status
        values["applied_at"] = _now() if apply_status == "APPLIED" else None
        if apply_status == "APPLIED":
            row = engine.fetchone("SELECT pipeline_stage FROM jobs WHERE id = ?", (job_id,))
            cur = (row or {}).get("pipeline_stage") or "DISCOVERED"
            if cur in ("DISCOVERED", "SHORTLISTED"):
                values["pipeline_stage"] = "APPLIED"
                values["stage_updated_at"] = _now()
        elif apply_status == "NEW":
            values["pipeline_stage"] = "DISCOVERED"
            values["stage_updated_at"] = _now()
    if notes is not None:
        values["notes"] = notes
    _update(engine, "jobs", job_id, values)
    return get_job(engine, job_id)


# ============================================================
# JOB READS (UI + Step 2)
# ============================================================

_STATUS_ORDER = "CASE apply_status WHEN 'NEW' THEN 0 WHEN 'APPLIED' THEN 1 WHEN 'SKIPPED' THEN 2 ELSE 3 END"
_ORDER_BY = f"ORDER BY scraped_date DESC, {_STATUS_ORDER}, match_score DESC, id DESC"


def _in(values):
    """'(?, ?, ?)' for an IN clause + the values as a list."""
    values = list(values)
    return "(" + ", ".join("?" for _ in values) + ")", values


def _actionable(strict=False):
    decisions, decision_params = _in(("SCRAPE_ELIGIBLE",) if strict else ACTIONABLE_DECISIONS)
    fits, fit_params = _in(BEST_FITS)
    return (f"((experience_decision IN {decisions} AND resume_fit IN {fits} AND apply_status != 'FILTERED') "
            f"OR apply_status = 'APPLIED')", decision_params + fit_params)


def _source_clause(sources):
    """'google' also matches 'google:linkedin', 'google:company', ..."""
    parts, params = [], []
    for source in sources:
        parts.append("(source = ? OR source LIKE ?)")
        params += [source, f"{source}:%"]
    return "(" + " OR ".join(parts) + ")", params


def resolve_date(value, today=None):
    """'today' / 'yesterday' / 'YYYY-MM-DD' -> ISO date; 'all' or empty -> None."""
    today = today or date.today()
    value = (value or "all").strip().lower()
    if value in ("", "all"):
        return None
    if value == "today":
        return today.isoformat()
    if value == "yesterday":
        return (today - timedelta(days=1)).isoformat()
    return date.fromisoformat(value).isoformat()


def job_conditions(filters=None):
    """WHERE clause for UI/export filters (date, source, fit, status, q, view, strict) -> (sql, params).

    strict=True hides jobs whose experience requirement is not stated (REVIEW_UNKNOWN)."""
    filters = filters or {}
    clauses, params = [], []

    def add(clause, values=()):
        clauses.append(clause)
        params.extend(values)

    if filters.get("view", "actionable") != "all":
        add(*_actionable(bool(filters.get("strict"))))
    day = resolve_date(filters.get("date"))
    if day:
        add("scraped_date = ?", [day])
    source = (filters.get("source") or "").strip()
    if source:
        add(*_source_clause([source]))
    if filters.get("fit"):
        add("resume_fit = ?", [filters["fit"]])
    if filters.get("status"):
        add("apply_status = ?", [filters["status"]])
    query = (filters.get("q") or "").strip().lower()
    if query:
        like = f"%{query}%"
        add("(LOWER(title) LIKE ? OR LOWER(company) LIKE ? OR LOWER(matched_skills) LIKE ?)", [like] * 3)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


def query_jobs(engine, filters=None, page=1, page_size=PAGE_SIZE):
    """One page of jobs (no descriptions) + total count, sorted like the Excel sheet."""
    page, page_size = max(1, int(page)), max(1, min(200, int(page_size)))
    where, params = job_conditions(filters)
    min_sal = float((filters or {}).get("min_salary") or 0)
    with engine.transaction() as tx:
        if min_sal > 0:
            sal_where = (f"{where} AND salary_text IS NOT NULL AND salary_text != ''" if where
                         else " WHERE salary_text IS NOT NULL AND salary_text != ''")
            all_rows = tx.fetchall(f"SELECT {_LIST_COLUMNS} FROM jobs{sal_where} {_ORDER_BY}", params)
            matched = []
            for row in all_rows:
                _, _, max_lpa = extract_salary_info(row.get("salary_text") or "")
                if max_lpa is not None and max_lpa >= min_sal:
                    matched.append(row)
            total = len(matched)
            pages = max(1, -(-total // page_size))
            page = min(page, pages)
            rows = matched[(page - 1) * page_size:page * page_size]
        else:
            total = tx.scalar(f"SELECT COUNT(*) FROM jobs{where}", params)
            pages = max(1, -(-total // page_size))
            page = min(page, pages)          # filters changed / last row moved: never an empty page 2 of 1
            rows = tx.fetchall(f"SELECT {_LIST_COLUMNS} FROM jobs{where} {_ORDER_BY} LIMIT ? OFFSET ?",
                               params + [page_size, (page - 1) * page_size])
    return {"items": rows, "total": total, "page": page, "page_size": page_size, "pages": pages}


def get_job(engine, job_id):
    return engine.fetchone("SELECT * FROM jobs WHERE id = ?", (job_id,))


def list_sources(engine):
    return [r["source"] for r in engine.fetchall("SELECT DISTINCT source FROM jobs ORDER BY source")]


def list_dates(engine, limit=30):
    return [r["scraped_date"] for r in engine.fetchall(
        "SELECT DISTINCT scraped_date FROM jobs WHERE scraped_date IS NOT NULL ORDER BY scraped_date DESC LIMIT ?",
        (int(limit),))]


def apply_queue(conn, sources=None, limit=10, min_score=0):
    """Best NEW, experience-eligible, strong/good-fit jobs, highest score first (Step 2)."""
    fits, params = _in(BEST_FITS)
    where = f"apply_status = 'NEW' AND experience_decision = 'SCRAPE_ELIGIBLE' AND resume_fit IN {fits}"
    if int(min_score or 0) > 0:
        where += " AND match_score >= ?"
        params.append(int(min_score))
    if sources:
        clause, source_params = _source_clause(sources)
        where += f" AND {clause}"
        params += source_params
    return conn.fetchall(f"SELECT * FROM jobs WHERE {where} ORDER BY match_score DESC, id ASC LIMIT ?",
                         params + [int(limit)])


def applied_today_count(engine, today=None):
    today = (today or date.today()).isoformat()
    return engine.scalar("SELECT COUNT(*) FROM jobs WHERE apply_status = 'APPLIED' AND substr(applied_at, 1, 10) = ?",
                         (today,)) or 0


def bulk_update_jobs(engine, job_ids, apply_status=None, pipeline_stage=None):
    """Bulk update apply_status or pipeline_stage for a list of job IDs. Returns updated count."""
    ids = [int(i) for i in (job_ids or [])]
    if not ids:
        return 0
    if apply_status is not None and apply_status not in APPLY_STATUSES:
        raise ValueError(f"Unknown apply status: {apply_status}")
    now = _now()
    count = 0
    for jid in ids:
        if pipeline_stage is not None:
            from core import pipeline
            if pipeline.update_job_pipeline(engine, jid, pipeline_stage=pipeline_stage):
                count += 1
        elif apply_status is not None:
            if update_job(engine, jid, apply_status=apply_status):
                count += 1
    return count


def kpis(engine, today=None):
    """Numbers for the UI cards."""
    today = (today or date.today()).isoformat()
    fits, fit_params = _in(BEST_FITS)
    queries = {
        "today_new": ("scraped_date = ? AND apply_status = 'NEW'", [today]),
        "strong_new": ("apply_status = 'NEW' AND resume_fit = 'STRONG_MATCH'", []),
        "ready": (f"apply_status = 'NEW' AND experience_decision = 'SCRAPE_ELIGIBLE' AND resume_fit IN {fits}",
                  fit_params),
        "applied": ("apply_status = 'APPLIED'", []),
        "total": ("1 = 1", []),
    }
    with engine.transaction() as tx:
        return {name: tx.scalar(f"SELECT COUNT(*) FROM jobs WHERE {where}", params)
                for name, (where, params) in queries.items()}


def status_counts(conn):
    """Counts for `main.py status`: totals, today's, and grouped lists of (value, count)."""
    counts = {}
    today = date.today().isoformat()
    actionable, actionable_params = _actionable()
    with conn.transaction() as tx:
        for column in ("source", "experience_decision", "resume_fit", "apply_status"):
            rows = tx.fetchall(f"SELECT COALESCE({column}, '-') AS value, COUNT(*) AS n FROM jobs "
                               f"GROUP BY COALESCE({column}, '-') ORDER BY COUNT(*) DESC")
            counts[column] = [(r["value"], r["n"]) for r in rows]
        counts["total"] = tx.scalar("SELECT COUNT(*) FROM jobs")
        counts["today_total"] = tx.scalar("SELECT COUNT(*) FROM jobs WHERE scraped_date = ?", (today,))
        counts["today_new"] = tx.scalar("SELECT COUNT(*) FROM jobs WHERE scraped_date = ? AND apply_status = 'NEW'",
                                        (today,))
        counts["sheet_rows"] = tx.scalar(f"SELECT COUNT(*) FROM jobs WHERE {actionable}", actionable_params)
    return counts


# ============================================================
# SCRAPE RUNS
# ============================================================

RUN_TYPES = ("jobs", "posts")


def create_run(engine, sources, params, total_target, run_type="jobs"):
    if run_type not in RUN_TYPES:
        raise ValueError(f"Unknown run type: {run_type}")
    _, run_id = engine.execute(
        "INSERT INTO scrape_runs (started_at, sources_json, params_json, total_target, total_saved, "
        "total_filtered, status, run_type) VALUES (?, ?, ?, ?, 0, 0, 'RUNNING', ?)",
        (_now(), json.dumps(sources), json.dumps(params), total_target, run_type))
    return run_id


_RUN_COLUMNS = {"finished_at", "status", "total_saved", "total_filtered", "total_target", "error_message"}


def update_run(engine, run_id, **values):
    if run_id is None:
        return
    unknown = set(values) - _RUN_COLUMNS
    if unknown:
        raise ValueError(f"Unknown scrape_runs columns: {sorted(unknown)}")
    _update(engine, "scrape_runs", run_id, values)


def finish_run(engine, run_id, status, saved, filtered, error=None):
    update_run(engine, run_id, finished_at=_now(), status=status, total_saved=saved,
               total_filtered=filtered, error_message=error)


def list_runs(engine, limit=50):
    runs = []
    for item in engine.fetchall("SELECT * FROM scrape_runs ORDER BY id DESC LIMIT ?", (int(limit),)):
        item["sources"] = json.loads(item.pop("sources_json") or "[]")
        item["params"] = json.loads(item.pop("params_json") or "{}")
        runs.append(item)
    return runs


def mark_stale_runs(engine):
    """Runs left RUNNING by a crashed/closed process -> FAILED (called at UI start)."""
    engine.execute("UPDATE scrape_runs SET status = 'FAILED', finished_at = ?, error_message = ? "
                   "WHERE status = 'RUNNING'", (_now(), "Interrupted (process ended)"))


# ============================================================
# SINGLE-SHEET EXCEL REPORT
# ============================================================

SHEET_NAME = "Jobs"
# (header, width)
SHEET_COLUMNS = [
    ("Date", 11), ("Status", 10), ("Match %", 9), ("Fit", 14), ("Job Title", 45),
    ("Company", 28), ("Location", 26), ("Source", 18), ("Posted", 15), ("Experience", 13),
    ("Apply Type", 13), ("Matched Skills", 45), ("Apply Link", 11), ("Notes", 30),
]
_EXPERIENCE_LABELS = {"SCRAPE_ELIGIBLE": "Eligible", "REVIEW_UNKNOWN": "Check JD", "SKIP_EXPERIENCED": "Too senior"}

_FILLS = {
    "STRONG_MATCH": PatternFill("solid", fgColor="C6EFCE"),   # soft green
    "GOOD_MATCH": PatternFill("solid", fgColor="FFF2CC"),     # soft yellow
    "APPLIED": PatternFill("solid", fgColor="DDEBF7"),        # soft blue
    "HEADER": PatternFill("solid", fgColor="1F4E78"),
}


def sheet_rows(conn, filters=None):
    """Rows for the Jobs sheet (actionable by default), sorted date desc / NEW first / score desc."""
    where, params = job_conditions(filters)
    return conn.fetchall(f"SELECT {_LIST_COLUMNS} FROM jobs{where} {_ORDER_BY}", params)


def _row_values(job):
    return [
        job["scraped_date"], job["apply_status"], job["match_score"], job["resume_fit"],
        job["title"], job["company"], job["location"], job["source"], job["posted_text"] or "",
        _EXPERIENCE_LABELS.get(job["experience_decision"], job["experience_decision"] or ""),
        job["apply_type"] or "", job["matched_skills"] or "", "Open" if job["job_url"] else "",
        job["notes"] or "",
    ]


def _style_sheet(ws, rows):
    header_font = Font(bold=True, color="FFFFFF")
    for col, (_, width) in enumerate(SHEET_COLUMNS, 1):
        cell = ws.cell(row=1, column=col)
        cell.font, cell.fill = header_font, _FILLS["HEADER"]
        ws.column_dimensions[get_column_letter(col)].width = width
    link_col = [h for h, _ in SHEET_COLUMNS].index("Apply Link") + 1
    for r, job in enumerate(rows, 2):
        fit_fill = _FILLS.get(job["resume_fit"])
        if fit_fill:
            ws.cell(row=r, column=4).fill = fit_fill
            ws.cell(row=r, column=3).fill = fit_fill
        if job["apply_status"] == "APPLIED":
            ws.cell(row=r, column=2).fill = _FILLS["APPLIED"]
        if job["job_url"]:
            link = ws.cell(row=r, column=link_col)
            link.hyperlink = job["job_url"]
            link.font = Font(color="0563C1", underline="single")
        ws.cell(row=r, column=5).alignment = Alignment(wrap_text=False)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(SHEET_COLUMNS))}{max(len(rows) + 1, 1)}"


def build_workbook(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([header for header, _ in SHEET_COLUMNS])
    for job in rows:
        ws.append(_row_values(job))
    _style_sheet(ws, rows)
    return wb


def export_excel(conn, xlsx_path=XLSX_PATH, filters=None):
    """Write the single "Jobs" sheet to a file. Returns the number of job rows written."""
    rows = sheet_rows(conn, filters)
    xlsx_path = Path(xlsx_path)
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    build_workbook(rows).save(xlsx_path)
    return len(rows)


def export_excel_bytes(engine, filters=None):
    """The same sheet as bytes (UI download). Returns (bytes, row_count)."""
    rows = sheet_rows(engine, filters)
    buffer = io.BytesIO()
    build_workbook(rows).save(buffer)
    return buffer.getvalue(), len(rows)


def safe_export(conn, xlsx_path=XLSX_PATH):
    """Export, but only warn (never crash) if Excel has the file open."""
    try:
        rows = export_excel(conn, xlsx_path)
        print(f"Excel saved: {xlsx_path} ({rows} actionable jobs in sheet '{SHEET_NAME}')")
    except PermissionError:
        print(f"WARNING: could not write {xlsx_path} (is it open in Excel?). "
              "Close it and run: python main.py export")


# ============================================================
# HIRING POSTS (LinkedIn recruiter posts with contact details)
# ============================================================

POST_STATUSES = ("NEW", "CONTACTED", "SKIPPED", "FILTERED")
CONTACT_FILTERS = ("has_email", "has_phone", "has_any")
POST_FIELDS = [c for c in POST_COLUMNS if c not in ("id", "scraped_at", "scraped_date")]
_POST_LIST_COLUMNS = (", ".join(c for c in POST_COLUMNS if c not in ("post_text", "image_ocr_text",
                                                                    "experience_evidence"))
                      + ", substr(post_text, 1, 280) AS snippet, "
                        "CASE WHEN image_ocr_text IS NULL OR image_ocr_text = '' THEN 0 ELSE 1 END AS has_ocr")
_POST_STATUS_ORDER = ("CASE status WHEN 'NEW' THEN 0 WHEN 'CONTACTED' THEN 1 WHEN 'SKIPPED' THEN 2 "
                      "ELSE 3 END")
_POST_ORDER_BY = (f"ORDER BY scraped_date DESC, {_POST_STATUS_ORDER}, "
                  "CASE WHEN has_email = 1 OR has_phone = 1 THEN 0 ELSE 1 END, match_score DESC, id DESC")


def post_fingerprint(text):
    """Same caption reposted by several recruiters -> one fingerprint (first 400 normalized chars)."""
    flat = re.sub(r"[^\w@+]+", " ", (text or "").lower()).strip()[:400]
    return hashlib.sha1(flat.encode("utf-8")).hexdigest() if len(flat) >= 40 else None


def make_post_key(post):
    """post_key: explicit key, else 'activity:<id>' from the post URL, else sha1(author|text)."""
    if post.get("post_key"):
        return str(post["post_key"])
    match = re.search(r"activity[:%3A]+(\d{15,22})", post.get("post_url") or "", re.IGNORECASE)
    if match:
        return f"activity:{match.group(1)}"
    raw = f"{_norm(post.get('author_url') or post.get('author_name'))}|{_norm(post.get('post_text'))[:400]}"
    return "hash:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


class SeenPosts:
    """post_keys + caption fingerprints already stored (one query at the start of a posts run)."""

    def __init__(self, keys=(), fingerprints=()):
        self.keys, self.fingerprints = set(keys), {f for f in fingerprints if f}

    @classmethod
    def load(cls, engine):
        rows = engine.fetchall("SELECT post_key, substr(post_text, 1, 1200) AS head FROM hiring_posts")
        return cls((r["post_key"] for r in rows), (post_fingerprint(r["head"]) for r in rows))

    def seen(self, key=None, text=None):
        return (key is not None and key in self.keys) or post_fingerprint(text) in self.fingerprints

    def add(self, post):
        self.keys.add(make_post_key(post))
        fingerprint = post_fingerprint(post.get("post_text"))
        if fingerprint:
            self.fingerprints.add(fingerprint)

    def __len__(self):
        return len(self.keys)


def save_post(engine, post):
    """Insert a hiring post if new (never overwrites: a status set by the user survives). True if inserted."""
    record = {field: post.get(field) for field in POST_FIELDS}
    record["post_key"] = make_post_key(post)[:POST_LENGTHS["post_key"]]
    record["status"] = record.get("status") or "NEW"
    if record["status"] not in POST_STATUSES:
        raise ValueError(f"Unknown post status: {record['status']}")
    record["match_score"] = int(record.get("match_score") or 0)
    record["has_email"] = 1 if (record.get("has_email") or record.get("primary_email")) else 0
    record["has_phone"] = 1 if (record.get("has_phone") or record.get("primary_phone")) else 0
    record["scraped_at"] = post.get("scraped_at") or _now()
    record["scraped_date"] = post.get("scraped_date") or record["scraped_at"][:10]
    for column, length in POST_LENGTHS.items():
        if record.get(column):
            record[column] = str(record[column])[:length]
    columns = list(record)
    statement = (f"{engine.insert_ignore} INTO hiring_posts ({', '.join(columns)}) "
                 f"VALUES ({', '.join('?' for _ in columns)})")
    rowcount, _ = engine.execute(statement, [record[c] for c in columns])
    return rowcount == 1


def _post_dict(row):
    if row is None:
        return None
    row = dict(row)
    row["has_email"], row["has_phone"] = bool(row.get("has_email")), bool(row.get("has_phone"))
    return row


def get_post(engine, post_id):
    return _post_dict(engine.fetchone("SELECT * FROM hiring_posts WHERE id = ?", (post_id,)))


def update_post(engine, post_id, status=None, notes=None):
    """UI edit: status (NEW / CONTACTED / SKIPPED / FILTERED) and/or notes."""
    values = {}
    if status is not None:
        if status not in POST_STATUSES:
            raise ValueError(f"Unknown post status: {status}")
        values["status"] = status
    if notes is not None:
        values["notes"] = notes
    _update(engine, "hiring_posts", post_id, values)
    return get_post(engine, post_id)


def post_conditions(filters=None):
    """WHERE clause for the posts list / export: date, contact, status, q, view -> (sql, params).

    Without a status, FILTERED posts (not hiring / off-stack / too senior) are hidden unless view='all'."""
    filters = filters or {}
    clauses, params = [], []

    def add(clause, values=()):
        clauses.append(clause)
        params.extend(values)

    status = (filters.get("status") or "").strip().upper()
    if status:
        if status not in POST_STATUSES:
            raise ValueError(f"Unknown post status: {status}")
        add("status = ?", [status])
    elif filters.get("view", "actionable") != "all":
        add("status != 'FILTERED'")
    day = resolve_date(filters.get("date"))
    if day:
        add("scraped_date = ?", [day])
    contact = (filters.get("contact") or "").strip().lower()
    if contact:
        if contact not in CONTACT_FILTERS:
            raise ValueError(f"Unknown contact filter: {contact}")
        add({"has_email": "has_email = 1", "has_phone": "has_phone = 1",
             "has_any": "(has_email = 1 OR has_phone = 1)"}[contact])
    query = (filters.get("q") or "").strip().lower()
    if query:
        like = f"%{query}%"
        columns = ("detected_role", "author_name", "author_headline", "all_emails", "all_phones", "matched_skills")
        add("(" + " OR ".join(f"LOWER(COALESCE({c}, '')) LIKE ?" for c in columns) + ")", [like] * len(columns))
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


def query_posts(engine, filters=None, page=1, page_size=PAGE_SIZE):
    """One page of posts (snippet instead of the full text) + total, in export order."""
    page, page_size = max(1, int(page)), max(1, min(200, int(page_size)))
    where, params = post_conditions(filters)
    with engine.transaction() as tx:
        total = tx.scalar(f"SELECT COUNT(*) FROM hiring_posts{where}", params)
        pages = max(1, -(-total // page_size))
        page = min(page, pages)
        rows = tx.fetchall(f"SELECT {_POST_LIST_COLUMNS} FROM hiring_posts{where} {_POST_ORDER_BY} "
                           "LIMIT ? OFFSET ?", params + [page_size, (page - 1) * page_size])
    items = [_post_dict(r) for r in rows]
    for item in items:
        item["has_ocr"] = bool(item.get("has_ocr"))
    return {"items": items, "total": total, "page": page, "page_size": page_size, "pages": pages}


def post_kpis(engine, today=None):
    """Numbers for the Hiring Posts cards (FILTERED posts not counted)."""
    today = (today or date.today()).isoformat()
    shown = "status != 'FILTERED'"
    queries = {
        "today_posts": (f"{shown} AND scraped_date = ?", [today]),
        "with_email": (f"{shown} AND has_email = 1", []),
        "with_phone": (f"{shown} AND has_phone = 1", []),
        "contacted": ("status = 'CONTACTED'", []),
        "total": (shown, []),
    }
    with engine.transaction() as tx:
        return {name: tx.scalar(f"SELECT COUNT(*) FROM hiring_posts WHERE {where}", params)
                for name, (where, params) in queries.items()}


def list_post_dates(engine, limit=30):
    return [r["scraped_date"] for r in engine.fetchall(
        "SELECT DISTINCT scraped_date FROM hiring_posts WHERE scraped_date IS NOT NULL "
        "ORDER BY scraped_date DESC LIMIT ?", (int(limit),))]


# ---------------------------------------------------------- agent-ready export (Excel + JSON)

POSTS_SHEET_NAME = "Hiring_Posts"
EXCEL_CELL_LIMIT = 32000
# (Excel header, JSON key, width)
POST_EXPORT_COLUMNS = [
    ("Date", "date", 11), ("Status", "status", 11), ("Match %", "match_percent", 9), ("Fit", "fit", 14),
    ("Detected Role", "detected_role", 30), ("Primary Email", "primary_email", 30),
    ("All Emails", "all_emails", 36), ("Primary Phone", "primary_phone", 16), ("All Phones", "all_phones", 30),
    ("Author Name", "author_name", 24), ("Author Headline / Company", "author_headline", 40),
    ("Author Profile URL", "author_profile_url", 40), ("Required Experience", "required_experience", 30),
    ("Matched Skills", "matched_skills", 36), ("Contact Source", "contact_source", 18),
    ("Posted", "posted", 10), ("Post URL", "post_url", 40), ("Post Description", "post_description", 80),
]


def required_experience(post):
    """'Eligible: 2-4 years' / 'Check post' / 'Too senior: 5+ years' from the stored decision + evidence."""
    decision, evidence = post.get("experience_decision"), (post.get("experience_evidence") or "").strip()
    if decision == "REVIEW_UNKNOWN" or not decision:
        return "Not stated"
    label = _EXPERIENCE_LABELS.get(decision, decision)
    return f"{label}: {evidence[:120]}" if evidence else label


def post_description(post, limit=EXCEL_CELL_LIMIT):
    """Caption + '[Image Text]' block when OCR ran, capped for Excel's cell limit."""
    text = (post.get("post_text") or "").strip()
    ocr = (post.get("image_ocr_text") or "").strip()
    if ocr:
        text = f"{text}\n\n[Image Text]\n{ocr}".strip()
    return text[:limit]


def _csv_list(value):
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def post_export_record(post, as_lists=False):
    """One post in export column order. as_lists=True (JSON): emails/phones/skills become lists."""
    values = [
        post.get("scraped_date") or "", post.get("status") or "", int(post.get("match_score") or 0),
        post.get("resume_fit") or "", post.get("detected_role") or "", post.get("primary_email") or "",
        post.get("all_emails") or "", post.get("primary_phone") or "", post.get("all_phones") or "",
        post.get("author_name") or "", post.get("author_headline") or "", post.get("author_url") or "",
        required_experience(post), post.get("matched_skills") or "", post.get("contact_source") or "",
        post.get("posted_text") or "", post.get("post_url") or "", post_description(post),
    ]
    record = dict(zip([key for _, key, _ in POST_EXPORT_COLUMNS], values))
    if as_lists:
        for key in ("all_emails", "all_phones", "matched_skills"):
            record[key] = _csv_list(record[key])
        record["id"] = post.get("id")
    return record


def posts_export_rows(engine, filters=None):
    """Full post rows (text included) for export, NEW and with-contact posts first."""
    where, params = post_conditions(filters)
    return engine.fetchall(f"SELECT * FROM hiring_posts{where} {_POST_ORDER_BY}", params)


def build_posts_workbook(posts):
    wb = Workbook()
    ws = wb.active
    ws.title = POSTS_SHEET_NAME
    ws.append([header for header, _, _ in POST_EXPORT_COLUMNS])
    for post in posts:
        ws.append(list(post_export_record(post).values()))
    header_font = Font(bold=True, color="FFFFFF")
    keys = [key for _, key, _ in POST_EXPORT_COLUMNS]
    for col, (_, _, width) in enumerate(POST_EXPORT_COLUMNS, 1):
        cell = ws.cell(row=1, column=col)
        cell.font, cell.fill = header_font, _FILLS["HEADER"]
        ws.column_dimensions[get_column_letter(col)].width = width
    link_cols = [keys.index(k) + 1 for k in ("author_profile_url", "post_url")]
    for r, post in enumerate(posts, 2):
        fit_fill = _FILLS.get(post.get("resume_fit"))
        if fit_fill:
            ws.cell(row=r, column=3).fill = fit_fill
            ws.cell(row=r, column=4).fill = fit_fill
        for col in link_cols:
            cell = ws.cell(row=r, column=col)
            if cell.value:
                cell.hyperlink = cell.value
                cell.font = Font(color="0563C1", underline="single")
        ws.cell(row=r, column=len(POST_EXPORT_COLUMNS)).alignment = Alignment(wrap_text=False, vertical="top")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(POST_EXPORT_COLUMNS))}{max(len(posts) + 1, 1)}"
    return wb


def export_posts_excel(engine, xlsx_path=None, filters=None):
    """Write the Hiring_Posts sheet to a file. Returns the number of post rows."""
    posts = posts_export_rows(engine, filters)
    xlsx_path = Path(xlsx_path or OUTPUT_DIR / "hiring_posts.xlsx")
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    build_posts_workbook(posts).save(xlsx_path)
    return len(posts)


def export_posts_excel_bytes(engine, filters=None):
    """The Hiring_Posts sheet as bytes (UI download). Returns (bytes, row_count)."""
    posts = posts_export_rows(engine, filters)
    buffer = io.BytesIO()
    build_posts_workbook(posts).save(buffer)
    return buffer.getvalue(), len(posts)


def export_posts_json(engine, filters=None):
    """Agent-ready list of posts: snake_case keys, emails / phones / skills as lists."""
    return [post_export_record(post, as_lists=True) for post in posts_export_rows(engine, filters)]
