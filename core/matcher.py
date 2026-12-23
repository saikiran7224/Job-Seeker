"""Deterministic job matching: experience parsing, configurable title filters, skill scoring.

Every source is scored exactly the same way. No AI, only regular expressions.
Skills come from the uploaded resume (app_config "skills"); filters from app_config "filters".
"""

import re

MAX_EXPERIENCE_YEARS = 2

# Numbers above this are almost never a candidate requirement
# ("over 50 years of experience serving customers").
_MAX_PLAUSIBLE_YEARS = 25


# ============================================================
# EXPERIENCE CLASSIFICATION
# ============================================================

_FRESHER_PATTERNS = [
    r"\bfresher(s)?\b",
    r"\bno experience required\b",
    r"\bzero years? of experience\b",
    r"\b0 years? of experience\b",
    r"\bwithout prior experience\b",
    r"\bcampus hire\b",
    r"\bentry[- ]level\b",
    r"\bnew grad(?:uate)?s?\b",
    r"\brecent graduates?\b",
    r"\bgraduate (?:engineer )?trainee\b",
]

_UNIT = r"(?:years?|yrs?)"
# (pattern, needs_context): patterns that already say "experience"/"minimum"/a range are trusted; a bare
# "N+ years" or "N years" needs a requirement cue after it ("4+ years in Java", "3 yrs building APIs").
_YEAR_PATTERNS = [
    (rf"\b(\d+)\s*\+?\s*(?:-|to)\s*(\d+)\s*\+?\s*{_UNIT}\b", False),                     # 3-5 yrs / 3 to 5 years
    (rf"\b(?:minimum|min\.?|at\s+least|atleast)\s+(?:of\s+)?(\d+)\s*\+?\s*{_UNIT}\b", False),  # minimum 4 years
    (rf"\b(\d+)\s*\+?\s*{_UNIT}\s+(?:of\s+)?(?:relevant\s+|total\s+|hands[\s-]on\s+|proven\s+|"
     rf"professional\s+|industry\s+|work\s+)?(?:experience|exp)\b", False),                # 3 years of experience
    (rf"\bexperience\s*(?:of|:|-)?\s*(\d+)\s*\+?\s*{_UNIT}\b", False),                    # experience: 3 years
    (rf"\b(\d+)\s*\+\s*{_UNIT}\b", True),                                                  # 4+ years in Java
    (rf"\b(\d+)\s*{_UNIT}\b", True),                                                       # 4 years with SAP
]
# After a bare "N years": words that make it a candidate requirement, not company history.
_REQUIREMENT_CUE = re.compile(
    r"^\s*(?:of\s+)?(?:in|with|on|using|building|developing|working|writing|designing|hands[\s-]on|as\s+an?|"
    r"as|into|across|programming|coding|software|backend|frontend|java|python|sap|\w+\s+(?:development|"
    r"experience|exposure))\b", re.IGNORECASE)
_COMPANY_HISTORY = re.compile(r"\b(?:we|our|company|founded|since|history|legacy|serving|in\s+business|"
                              r"warranty|old|age[ds]?|anniversary|journey)\b", re.IGNORECASE)

_PREFERRED_WORDS = ("preferred", "preferably", "nice to have", "good to have", "desirable", "bonus")


def _normalize_dashes(text):
    return text.replace("–", "-").replace("—", "-").replace("−", "-")


def _find_requirements(text):
    """Return [{years, max_years, preferred, evidence}] for every experience requirement in text.

    The word "experience" is not required ("4+ years in Java", "3-5 yrs building APIs", "minimum 4
    years with SAP"), but calendar years (2021-2025), numbers above 25 and company history
    ("our company has 30 years in business") are ignored.
    """
    found = []
    for section in re.split(r"[\n.;]", text):
        section = section.strip()
        if not section or not re.search(rf"\d\s*\+?\s*{_UNIT}\b", section):
            continue
        mentions_experience = re.search(r"\bexp(?:erience[sd]?|\.)?\b", section)
        if not mentions_experience and _COMPANY_HISTORY.search(section):
            continue
        is_preferred = any(word in section for word in _PREFERRED_WORDS)
        claimed = []
        for pattern, needs_context in _YEAR_PATTERNS:
            for match in re.finditer(pattern, section):
                # Prefer a complete range match over a number inside it.
                if any(match.start() < end and start < match.end() for start, end in claimed):
                    continue
                if needs_context and not mentions_experience \
                        and not _REQUIREMENT_CUE.match(section[match.end():]):
                    continue
                claimed.append(match.span())
                numbers = [int(v) for v in match.groups() if v is not None]
                if not numbers or max(numbers) > _MAX_PLAUSIBLE_YEARS:
                    continue
                low, high = min(numbers), max(numbers)
                if high < low:
                    continue
                found.append({"years": low, "max_years": high, "preferred": is_preferred, "evidence": section})
    return found


def range_too_senior(low, high, max_years):
    """A wide mid-senior band like '2-7 Yrs' or '2-10 Yrs' for a 2-year candidate: the minimum is
    already at your limit and the upper end is 4+ years above it (keeps 0-2, 1-3, 2-4, 1-4)."""
    return high is not None and low >= max_years and high >= max_years + 4


def classify_experience(description, max_years=MAX_EXPERIENCE_YEARS):
    """Classify a job description against the candidate's experience.

    Returns (decision, evidence) where decision is one of
    SCRAPE_ELIGIBLE, SKIP_EXPERIENCED, REVIEW_UNKNOWN.
    """
    text = _normalize_dashes((description or "").lower())

    for pattern in _FRESHER_PATTERNS:
        if re.search(pattern, text):
            return "SCRAPE_ELIGIBLE", "Explicit fresher requirement"

    found = _find_requirements(text)
    if not found:
        return "REVIEW_UNKNOWN", "No clear mandatory experience duration found"

    mandatory = [item for item in found if not item["preferred"]]
    if not mandatory:
        return "REVIEW_UNKNOWN", "Only preferred experience was mentioned"

    highest = max(item["years"] for item in mandatory)
    evidence = "; ".join(dict.fromkeys(item["evidence"] for item in mandatory))
    if highest > max_years:
        return "SKIP_EXPERIENCED", evidence
    if any(range_too_senior(item["years"], item["max_years"], max_years) for item in mandatory):
        return "SKIP_EXPERIENCED", f"{evidence} (wide mid-senior range)"
    return "SCRAPE_ELIGIBLE", evidence


# ============================================================
# CONFIGURABLE RULES (title filters + weighted skills)
# ============================================================
# Every list below is the DEFAULT; the UI stores edited copies in app_config
# ("filters" and "skills") and scrapers build a MatchRules from them.
# Keywords may be plain words ("avp", "head of", ".net") or regular expressions.

DEFAULT_SKIP_TITLE_KEYWORDS = [
    "senior", "sr", "staff", "principal", "lead", "architect", "manager", "director",
    "head of", "vp", "avp", "vice president", "distinguished", "fellow",
    "iii", "iv", "sde 3", "sde 4", "engineer 3", "developer 3",
    "trainer", "faculty", "instructor", "tutor", "walk-in", "walk in", "walkin",
]

# Off-stack roles: skipped unless the title also names your own stack. Keywords that match
# one of YOUR skills are ignored automatically (a Python resume never filters "Python" titles).
DEFAULT_OFF_STACK_KEYWORDS = [
    ".net", "dot net", "dotnet", "c#", "python", "php", "ruby", "golang", "go developer", "ios", "android", "flutter",
    "qa", "sdet", "test", "testing", "data analyst", "data scientist", "machine learning",
    "ml engineer", "salesforce", "sap", "ui/ux", "designer", "mern", "mean", "wordpress",
    "node", "servicenow", "pega", "guidewire", "avaloq",
    "java", "spring", "spring boot", "react", "angular", "full stack", "fullstack",
]
# Added to existing installs' stored filters once (see storage.seed_defaults); removals are respected after.
OFF_STACK_ADDED_V2 = ["java", "spring", "spring boot", "react", "angular", "full stack", "fullstack"]

# Off-stack keywords that belong together: when your resume keeps one (e.g. a QA resume keeps
# "qa"), the rest of its family is kept too (so "SDET" / "Test Engineer" titles still show).
OFF_STACK_FAMILIES = [
    {"qa", "sdet", "test", "testing"},
    {".net", "dot net", "dotnet", "c#"},
    {"machine learning", "ml engineer", "data scientist"},
    {"node", "mern", "mean"},
    {"ui/ux", "designer"},
    {"ios", "android", "flutter"},
    {"java", "spring", "spring boot"},
    {"full stack", "fullstack"},
]

# Extra "this is my stack" title keywords. Your top two skills are always added automatically.
DEFAULT_STACK_TITLE_KEYWORDS = []
DEFAULT_IGNORED_GOOGLE_BOARDS = ["jobrapido", "jobleads", "bebee"]

# Neutral starter skills (name, regex, weight), used only until a resume is uploaded:
# uploading a resume replaces them with the skills found in it.
# Weight 3 = core, 2 = secondary, 1 = tool. The top two skills decide STRONG / GOOD fit.
STARTER_SKILLS = [
    ("REST APIs", r"\brest(?:ful)?\s*(?:apis?|services?)?\b|\bweb\s*services?\b", 3),
    ("SQL", r"\b(?:sql|mysql|postgres(?:ql)?|oracle)\b", 3),
    ("Microservices", r"\bmicroservices?\b", 2),
    ("Docker", r"\bdocker\b", 2),
    ("Cloud (AWS / Azure / GCP)", r"\b(?:aws|azure|gcp|google\s+cloud)\b", 2),
    ("Git", r"\bgit\b", 1),
    ("CI/CD", r"\bci\s*/\s*cd\b|\bjenkins\b|\bgithub\s+actions\b", 1),
    ("Agile / Scrum", r"\b(?:agile|scrum)\b", 1),
]
DEFAULT_SKILLS = [{"name": n, "pattern": p, "weight": w} for n, p, w in STARTER_SKILLS]

# A strong match hits ~18 weighted points (fewer if the skill list itself is small).
SCORE_BENCHMARK = 18

_REGEX_HINT = re.compile(r"\\[bswd]|\(\?|\[|\]|\|")


def keyword_pattern(keyword):
    """Plain keyword -> word-bounded regex ('head of' -> \\bhead\\s+of\\b); regexes pass through."""
    keyword = (keyword or "").strip()
    if _REGEX_HINT.search(keyword):
        return keyword
    # "Order-to-Cash" == "Order to Cash" == "order - to - cash": hyphens and spaces are interchangeable
    parts = [part for part in re.split(r"[\s\-–—]+", keyword.lower()) if part]
    body = r"[\s\-–—]+".join(re.escape(part) for part in parts)
    prefix = r"\b" if re.match(r"\w", keyword) else ""
    suffix = r"\b" if re.search(r"\w$", keyword) else ""
    return f"{prefix}{body}{suffix}"


def _compile(keywords):
    compiled = []
    for keyword in keywords or []:
        try:
            compiled.append((keyword, re.compile(keyword_pattern(keyword), re.IGNORECASE)))
        except re.error:
            print(f"  ignoring invalid filter keyword: {keyword!r}")
    return compiled


def _stem(word):
    return word[:5] if len(word) >= 5 else word


_SHORT_WORD_SUFFIXES = ("", "s", "es", "er", "ers", "ing", "ed")


def _word_matches(word, skill_word):
    """Long words: shared 5-letter stem ('analyst' ~ 'analysis'). Short words: the same word or a plain
    inflection ('test' ~ 'testing'), never a longer word ('java' is not 'javascript')."""
    if len(word) >= 5:
        return skill_word.startswith(_stem(word))
    return any(skill_word == word + suffix for suffix in _SHORT_WORD_SUFFIXES)


def _stem_match(keyword, skill_name):
    """'test' ~ 'Manual Testing', 'data analyst' ~ 'Data Analysis': every keyword word
    matches some word of the skill name."""
    words = re.findall(r"[a-z0-9#+.]+", keyword.lower())
    skill_words = re.findall(r"[a-z0-9#+.]+", skill_name.lower())
    return bool(words) and all(any(_word_matches(w, sw) for sw in skill_words) for w in words)


class MatchRules:
    """Compiled, configurable filters + weighted skills used by every scraper."""

    def __init__(self, skip_title_keywords=None, off_stack_keywords=None, stack_title_keywords=None,
                 ignored_google_boards=None, skills=None, allow_intern=False, target_titles=None):
        self.allow_intern = allow_intern
        self.skip_title = _compile(DEFAULT_SKIP_TITLE_KEYWORDS if skip_title_keywords is None else skip_title_keywords)
        off_stack = _compile(DEFAULT_OFF_STACK_KEYWORDS if off_stack_keywords is None else off_stack_keywords)
        self.stack_title = _compile(DEFAULT_STACK_TITLE_KEYWORDS if stack_title_keywords is None
                                    else stack_title_keywords)
        boards = DEFAULT_IGNORED_GOOGLE_BOARDS if ignored_google_boards is None else ignored_google_boards
        self.ignored_google_boards = [b.strip().lower() for b in boards if b.strip()]
        self.skills = []
        for skill in DEFAULT_SKILLS if not skills else skills:
            pattern = skill.get("pattern") or keyword_pattern(skill["name"])
            try:
                self.skills.append((skill["name"], re.compile(pattern, re.IGNORECASE), int(skill.get("weight", 1))))
            except re.error:
                print(f"  ignoring invalid skill pattern for {skill['name']!r}")
        # Highest weights first (stable): core skills, then secondary ones fill any gap.
        ranked = [name for name, _, _ in sorted(self.skills, key=lambda s: -s[2])]
        self.primary = ranked[:1]         # e.g. Java
        self.secondary = ranked[1:3]      # e.g. Spring Boot, Microservices
        # Your own stack: titles naming your top two skills are never "off-stack",
        # and off-stack keywords matching any of your core/secondary skills are dropped.
        patterns = {name: regex for name, regex, _ in self.skills}
        self.stack_title += [(name, patterns[name]) for name in ranked[:2]]
        known = [(name, regex) for name, regex, weight in self.skills if weight >= 2]
        targets = [t for t in (target_titles or []) if isinstance(t, str) and t.strip()]
        self.off_stack = [(kw, rx) for kw, rx in off_stack
                          if not any(rx.search(name) or regex.search(kw) or _stem_match(kw, name)
                                     for name, regex in known)
                          and not any(rx.search(t) for t in targets)]
        kept = {kw.strip().lower() for kw, _ in off_stack} - {kw.strip().lower() for kw, _ in self.off_stack}
        family = set().union(*[f for f in OFF_STACK_FAMILIES if f & kept]) if kept else set()
        self.off_stack = [(kw, rx) for kw, rx in self.off_stack if kw.strip().lower() not in family]
        # Your own target titles are never excluded (e.g. "QA Lead" keeps "lead" titles).
        self.skip_title = [(kw, rx) for kw, rx in self.skip_title if not any(rx.search(t) for t in targets)]
        total_weight = sum(w for _, _, w in self.skills) or 1
        self.benchmark = min(SCORE_BENCHMARK, total_weight)

    @classmethod
    def from_config(cls, filters=None, skills=None, allow_intern=False, target_titles=None):
        filters = filters or {}
        return cls(filters.get("skip_title_keywords"), filters.get("off_stack_keywords"),
                   filters.get("stack_title_keywords"), filters.get("ignored_google_boards"),
                   skills, allow_intern, target_titles)

    def is_ignored_board(self, via):
        via = (via or "").lower()
        return any(board in via for board in self.ignored_google_boards)


DEFAULT_RULES = MatchRules()


# ============================================================
# TITLE PRE-FILTER
# ============================================================

_INTERN_PATTERN = r"\bintern(?:ship)?\b"


def title_skip_reason(title, allow_intern=False, rules=None):
    """Return a reason string if the title is obviously mismatched, else None."""
    rules = rules or DEFAULT_RULES
    allow_intern = allow_intern or rules.allow_intern
    text = title or ""
    for keyword, regex in rules.skip_title:
        if regex.search(text):
            return f"excluded title ({keyword})"
    if not allow_intern and re.search(_INTERN_PATTERN, text, re.IGNORECASE):
        return "internship title"
    if not any(regex.search(text) for _, regex in rules.stack_title):
        for keyword, regex in rules.off_stack:
            if regex.search(text):
                return f"off-stack title ({keyword})"
    return None


# ============================================================
# RESUME SKILL MATCHING
# ============================================================

def match_resume(title, description, rules=None):
    """Score a job against the configured skills.

    Returns (fit, match_score 0-100, matched_skills comma string).
    STRONG: primary skill + one of the next two core skills, score >= 50.
    GOOD:   primary or second core skill, score >= 30.
    Nothing is GOOD/STRONG without at least one Core (weight 3) skill of yours in the job.
    """
    rules = rules or DEFAULT_RULES
    combined = f"{title}\n{description}"
    matched, raw_score = [], 0
    for name, regex, weight in rules.skills:
        if regex.search(combined):
            matched.append(name)
            raw_score += weight

    match_score = min(100, round((raw_score / rules.benchmark) * 100))
    has_primary = any(name in matched for name in rules.primary)
    has_secondary = any(name in matched for name in rules.secondary)
    has_second_core = any(name in matched for name in rules.secondary[:1])

    core = {name for name, _, weight in rules.skills if weight >= 3}
    has_core = not core or any(name in core for name in matched)
    if not has_core:                 # only supporting skills overlap: never GOOD/STRONG
        return ("PARTIAL_MATCH" if match_score >= 20 else "LOW_MATCH"), match_score, ", ".join(matched)
    if has_primary and has_secondary and match_score >= 50:
        fit = "STRONG_MATCH"
    elif (has_primary or has_second_core) and match_score >= 30:
        fit = "GOOD_MATCH"
    elif match_score >= 20:
        fit = "PARTIAL_MATCH"
    else:
        fit = "LOW_MATCH"
    if fit in ("PARTIAL_MATCH", "LOW_MATCH") and _title_names_primary(title, description, rules):
        fit = "GOOD_MATCH"            # e.g. "SAP SD Consultant" for an SAP SD resume, thin JD
    return fit, match_score, ", ".join(matched)


def _title_names_primary(title, description, rules):
    """The title contains your #1 skill and the description mentions at least one of your skills."""
    patterns = {name: regex for name, regex, _ in rules.skills}
    primary = [patterns[name] for name in rules.primary if name in patterns]
    return (any(regex.search(title or "") for regex in primary)
            and any(regex.search(description or "") for _, regex, _ in rules.skills))


# ============================================================
# CARD-LEVEL CHECKS (before opening a job page)
# ============================================================

def card_experience_range(text):
    """(min, max) years from a card label: '3-6 Yrs' -> (3, 6), '2+ years' -> (2, None),
    '4 yrs' -> (4, 4). None if absent."""
    match = re.search(r"(\d+)\s*(\+|-|–|to)?\s*(\d+)?\s*(?:yrs?|years?)", (text or "").lower())
    if not match:
        return None
    low = int(match.group(1))
    if match.group(3):
        return low, int(match.group(3))
    return low, (None if match.group(2) == "+" else low)


def card_min_experience(text):
    """Minimum years from a card label like '3-6 Yrs', '2+ years', '0 - 2 yrs'. None if absent."""
    found = card_experience_range(text)
    return found[0] if found else None


def card_experience_skip_reason(text, max_years):
    """Why a card's experience label rules the job out ('3-6 Yrs' or '2-7 Yrs' for 2 years), else None."""
    found = card_experience_range(text)
    if not found:
        return None
    low, high = found
    if low > max_years:
        return f"experience {text.strip()} > {max_years} yrs"
    if range_too_senior(low, high, max_years):
        return f"experience {text.strip()} is a mid-senior range"
    return None


def posted_age_days(posted_text):
    """Approximate age in days of '6 hours ago' / '1 day ago' / '2 weeks ago' / 'yesterday'. None if unknown."""
    text = (posted_text or "").lower().strip()
    if not text:
        return None
    if re.search(r"just now|just posted|today|few hours|\b(?:minute|hour)s?\b", text):
        return 0
    if "yesterday" in text:
        return 1
    match = re.search(r"(\d+)\s*\+?\s*(day|week|month)s?", text)
    if not match:
        return None
    return int(match.group(1)) * {"day": 1, "week": 7, "month": 30}[match.group(2)]


def is_fresh(posted_text, days):
    """True if the posting is within `days` days (unknown age counts as fresh)."""
    age = posted_age_days(posted_text)
    return age is None or age <= days


def _salary_unit_to_lpa(val, unit_text, full_text):
    """Convert numeric salary match to annual LPA (float) for uniform comparison."""
    u = (unit_text or "").lower()
    full = (full_text or "").lower()
    if any(k in u for k in ("lpa", "l.p.a", "lakh", "lac")):
        return val if 0.5 <= val <= 200 else None
    if "k" in u and "$" in full:
        return round(val * 0.85, 2) if 1 <= val <= 1000 else None
    if "$" in full or "usd" in full:
        return round((val * 85) / 100000, 2) if val >= 1000 else None
    if any(k in full for k in ("/month", "per month", "/mo", "p.m", "monthly")):
        return round((val * 12) / 100000, 2) if 5000 <= val <= 2000000 else None
    return round(val / 100000, 2) if 100000 <= val <= 20000000 else None


def extract_salary_info(text):
    """Extract normalized display salary string and (min_lpa, max_lpa) bounds from text."""
    raw = re.sub(r"\s+", " ", text or "").strip()
    if not raw:
        return "", None, None

    # 1. LPA / Lakhs range or single value: "6 - 10 LPA", "₹ 8.5 LPA", "5 to 9 Lakhs P.A."
    lpa_range = re.search(
        r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d+)?)\s*(?:-|to|–|—)\s*(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d+)?)\s*(lpa|l\.p\.a\.?|lakhs?(?:\s*(?:p\.?a\.?|per\s+annum))?|lacs?(?:\s*(?:p\.?a\.?|per\s+annum))?)",
        raw, re.IGNORECASE)
    if lpa_range:
        lo, hi = float(lpa_range.group(1)), float(lpa_range.group(2))
        if 0.5 <= lo <= hi <= 200:
            return f"{lo:g}-{hi:g} LPA", lo, hi

    lpa_single = re.search(
        r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d+)?)\s*\+?\s*(lpa|l\.p\.a\.?|lakhs?(?:\s*(?:p\.?a\.?|per\s+annum))?|lacs?(?:\s*(?:p\.?a\.?|per\s+annum))?)",
        raw, re.IGNORECASE)
    if lpa_single:
        val = float(lpa_single.group(1))
        if 0.5 <= val <= 200:
            return f"{val:g} LPA", val, val

    # 2. USD "$100k - $130k" / "$120k"
    usd_k = re.search(
        r"\$\s*(\d+(?:\.\d+)?)\s*k(?:\s*(?:-|to|–|—)\s*\$?\s*(\d+(?:\.\d+)?)\s*k)?",
        raw, re.IGNORECASE)
    if usd_k:
        lo = float(usd_k.group(1))
        hi = float(usd_k.group(2)) if usd_k.group(2) else lo
        lo_lpa = _salary_unit_to_lpa(lo, "k", "$")
        hi_lpa = _salary_unit_to_lpa(hi, "k", "$")
        if hi_lpa is not None:
            disp = f"${lo:g}k-${hi:g}k" if usd_k.group(2) else f"${lo:g}k"
            return disp, lo_lpa, hi_lpa

    # 3. INR explicit numbers: "₹6,00,000 - ₹10,00,000" or "Rs. 45,000/month"
    inr_m = re.search(
        r"(?:₹|rs\.?|inr)\s*(\d[\d,]{3,9})(?:\s*(?:-|to|–|—)\s*(?:₹|rs\.?|inr)?\s*(\d[\d,]{3,9}))?\s*(?:/\s*(?:month|mo|year|yr)|per\s+(?:month|annum)|p\.?[am]\.?)?",
        raw, re.IGNORECASE)
    if inr_m:
        full = inr_m.group(0)
        lo_raw = float(inr_m.group(1).replace(",", ""))
        hi_raw = float(inr_m.group(2).replace(",", "")) if inr_m.group(2) else lo_raw
        lo_lpa = _salary_unit_to_lpa(lo_raw, "", full)
        hi_lpa = _salary_unit_to_lpa(hi_raw, "", full)
        if hi_lpa is not None:
            return re.sub(r"\s+", " ", full).strip()[:40], lo_lpa, hi_lpa

    return "", None, None


def is_relevant(job, strict=False):
    """Actionable job: not too senior, strong/good resume fit. Drives NEW vs FILTERED.

    strict=True (Strict experience setting): the job must also state a fitting experience range.
    """
    decisions = ("SCRAPE_ELIGIBLE",) if strict else ("SCRAPE_ELIGIBLE", "REVIEW_UNKNOWN")
    return (job.get("experience_decision") in decisions
            and job.get("resume_fit") in ("STRONG_MATCH", "GOOD_MATCH"))


_STOP_ROLE_WORDS = {"in", "at", "for", "and", "or", "the", "of", "to", "with", "job", "jobs", "role", "position"}


def apply_search_criteria(job, search_mode="resume", min_salary=0, target_location="", queries=None):
    """Enrich salary metadata and optionally score by Role + Experience + Location + Expected Salary."""
    combined = f"{job.get('salary_text') or ''}\n{job.get('title') or ''}\n{job.get('description') or ''}"
    sal_text, _, max_lpa = extract_salary_info(combined)
    if not job.get("salary_text") and sal_text:
        job["salary_text"] = sal_text

    min_sal = float(min_salary or 0)
    if search_mode == "basic" and job.get("experience_decision") != "SKIP_SENIOR":
        role_text = job.get("search_query") or " ".join(queries or ())
        role_words = [w for w in re.findall(r"[a-z0-9\+#]+", role_text.lower())
                      if len(w) >= 2 and w not in _STOP_ROLE_WORDS]
        title_low = (job.get("title") or "").lower()
        body_low = f"{title_low}\n{(job.get('description') or '').lower()}"
        if role_text.strip() and role_text.strip().lower() in title_low:
            role_pts = 55
        elif role_words:
            in_title = sum(1 for w in role_words if w in title_low) / len(role_words)
            in_body = sum(1 for w in role_words if w in body_low) / len(role_words)
            role_pts = round(55 * max(in_title, 0.7 * in_body))
        else:
            role_pts = 40

        exp_pts = 20 if job.get("experience_decision") == "SCRAPE_ELIGIBLE" else 12
        loc_q = (target_location or "").strip().lower()
        loc_words = [w for w in re.findall(r"[a-z]+", loc_q) if len(w) >= 3 and w not in ("india", "remote", "anywhere")]
        job_loc_low = f"{(job.get('location') or '').lower()} {title_low}"
        if not loc_words or any(w in job_loc_low or w in body_low for w in loc_words):
            loc_pts = 15
        else:
            loc_pts = 4
        sal_pts = 10 if (min_sal <= 0 or (max_lpa is not None and max_lpa >= min_sal)) else 5
        skill_bonus = min(10, round((job.get("match_score") or 0) * 0.1))
        basic_score = min(100, role_pts + exp_pts + loc_pts + sal_pts + skill_bonus)

        if basic_score >= 70:
            basic_fit = "STRONG_MATCH"
        elif basic_score >= 45:
            basic_fit = "GOOD_MATCH"
        elif basic_score >= 25:
            basic_fit = "PARTIAL_MATCH"
        else:
            basic_fit = "LOW_MATCH"

        if basic_score > (job.get("match_score") or 0) or job.get("resume_fit") in ("LOW_MATCH", "PARTIAL_MATCH", None):
            job["match_score"] = basic_score
            job["resume_fit"] = basic_fit
        if not job.get("matched_skills") and role_words:
            hits = [w for w in role_words if w in body_low][:5]
            if hits:
                job["matched_skills"] = ", ".join(hits)

    if min_sal > 0 and max_lpa is not None and max_lpa < min_sal:
        job["resume_fit"] = "LOW_MATCH"
        job["match_score"] = min(int(job.get("match_score") or 0), 25)
        ev = job.get("experience_evidence") or ""
        note = f"Salary {job.get('salary_text') or f'{max_lpa:g} LPA'} < {min_sal:g} LPA"
        if note not in ev:
            job["experience_evidence"] = f"{ev} | {note}".strip(" |")
    return job


def evaluate_job(job, max_years=MAX_EXPERIENCE_YEARS, rules=None):
    """Add experience + resume-fit + salary fields to a job dict (in place) and return it."""
    decision, evidence = classify_experience(job.get("description", ""), max_years)
    fit, score, skills = match_resume(job.get("title", ""), job.get("description", ""), rules)
    sal_text, _, _ = extract_salary_info(f"{job.get('salary_text') or ''}\n{job.get('title', '')}\n{job.get('description', '')}")
    job.update(
        experience_decision=decision,
        experience_evidence=evidence,
        resume_fit=fit,
        match_score=score,
        matched_skills=skills,
    )
    if sal_text and not job.get("salary_text"):
        job["salary_text"] = sal_text
    return job
