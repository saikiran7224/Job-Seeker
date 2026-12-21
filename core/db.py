"""Pure-Python database layer: stdlib sqlite3 (default) or PyMySQL (optional). No compiled extensions.

Backend selection (first match wins):
  1. DB_URL                       e.g. mysql+pymysql://user:pass@localhost:3306/jobs
  2. MYSQL_HOST (+ MYSQL_USER, MYSQL_PASSWORD, MYSQL_DATABASE, MYSQL_PORT)
  3. SQLite file output/jobs.db   (default; existing rows are migrated in place)

Values are read from the environment or from a local .env file.

SQL is written once with `?` placeholders; the MySQL backend converts them to `%s`.
Rows come back as plain dicts.

    database = get_engine()                       # shared, schema-ready Database
    database.fetchall("SELECT * FROM jobs WHERE source = ?", ("naukri",))
    with database.transaction() as tx:            # several statements, one commit
        tx.execute("UPDATE resumes SET is_active = 0")
"""

import os
import queue
import sqlite3
import threading
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, unquote_plus, urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SQLITE_PATH = BASE_DIR / "output" / "jobs.db"
ENV_FILE = BASE_DIR / ".env"

# ============================================================
# SCHEMA (same 5 tables on both backends)
# ============================================================

# Column definitions: (name, portable type). Types are mapped per backend in _column_sql().
TABLES = {
    "resumes": [
        ("id", "PK"),
        ("filename", "VARCHAR(255) NOT NULL"),
        ("file_path", "VARCHAR(1024) NOT NULL"),       # local path, never a BLOB
        ("raw_text", "LONGTEXT"),
        ("skills_json", "TEXT"),
        ("experience_years", "FLOAT"),
        ("contact_json", "TEXT"),
        ("is_active", "BOOL NOT NULL DEFAULT 0"),
        ("uploaded_at", "VARCHAR(19) NOT NULL"),
    ],
    "app_config": [
        ("config_key", "VARCHAR(64) NOT NULL PRIMARY KEY"),
        ("value_json", "LONGTEXT NOT NULL"),
        ("updated_at", "VARCHAR(19) NOT NULL"),
    ],
    "scrape_runs": [
        ("id", "PK"),
        ("started_at", "VARCHAR(19) NOT NULL"),
        ("finished_at", "VARCHAR(19)"),
        ("sources_json", "TEXT"),
        ("params_json", "TEXT"),
        ("total_target", "INTEGER DEFAULT 0"),
        ("total_saved", "INTEGER DEFAULT 0"),
        ("total_filtered", "INTEGER DEFAULT 0"),
        ("status", "VARCHAR(16) NOT NULL DEFAULT 'RUNNING'"),
        ("error_message", "TEXT"),
        ("run_type", "VARCHAR(16) NOT NULL DEFAULT 'jobs'"),     # 'jobs' or 'posts'
    ],
    "jobs": [
        ("id", "PK"),
        ("job_key", "VARCHAR(512) NOT NULL UNIQUE"),
        ("source", "VARCHAR(64) NOT NULL"),
        ("title", "VARCHAR(500) NOT NULL"),
        ("company", "VARCHAR(255)"),
        ("location", "VARCHAR(255)"),
        ("job_url", "TEXT"),
        ("search_query", "VARCHAR(255)"),
        ("experience_decision", "VARCHAR(32)"),
        ("experience_evidence", "TEXT"),
        ("resume_fit", "VARCHAR(32)"),
        ("match_score", "INTEGER DEFAULT 0"),
        ("matched_skills", "TEXT"),
        ("description", "LONGTEXT"),
        ("apply_status", "VARCHAR(16) NOT NULL DEFAULT 'NEW'"),
        ("applied_at", "VARCHAR(19)"),
        ("notes", "TEXT"),
        ("scraped_at", "VARCHAR(19) NOT NULL"),
        ("scraped_date", "VARCHAR(10)"),
        ("posted_text", "VARCHAR(64)"),
        ("apply_type", "VARCHAR(64)"),
        ("run_id", "INTEGER REFERENCES scrape_runs(id)"),
        ("pipeline_stage", "VARCHAR(24) NOT NULL DEFAULT 'DISCOVERED'"),
        ("follow_up_at", "VARCHAR(19)"),
        ("interview_at", "VARCHAR(19)"),
        ("salary_text", "VARCHAR(128)"),
        ("contact_person", "VARCHAR(255)"),
        ("stage_updated_at", "VARCHAR(19)"),
    ],
    # LinkedIn hiring posts (recruiter posts with contact details), one row per post.
    "hiring_posts": [
        ("id", "PK"),
        ("post_key", "VARCHAR(255) NOT NULL UNIQUE"),
        ("post_url", "TEXT"),
        ("search_query", "VARCHAR(255)"),
        ("author_name", "VARCHAR(255)"),
        ("author_headline", "VARCHAR(500)"),
        ("author_url", "VARCHAR(1024)"),
        ("detected_role", "VARCHAR(255)"),
        ("primary_email", "VARCHAR(255)"),
        ("all_emails", "TEXT"),
        ("primary_phone", "VARCHAR(32)"),
        ("all_phones", "TEXT"),
        ("has_email", "BOOL NOT NULL DEFAULT 0"),
        ("has_phone", "BOOL NOT NULL DEFAULT 0"),
        ("contact_source", "VARCHAR(32)"),
        ("experience_decision", "VARCHAR(32)"),
        ("experience_evidence", "TEXT"),
        ("resume_fit", "VARCHAR(32)"),
        ("match_score", "INTEGER DEFAULT 0"),
        ("matched_skills", "TEXT"),
        ("post_text", "LONGTEXT"),
        ("image_ocr_text", "LONGTEXT"),
        ("posted_text", "VARCHAR(64)"),
        ("scraped_date", "VARCHAR(10)"),
        ("scraped_at", "VARCHAR(19) NOT NULL"),
        ("status", "VARCHAR(16) NOT NULL DEFAULT 'NEW'"),
        ("notes", "TEXT"),
        ("run_id", "INTEGER REFERENCES scrape_runs(id)"),
    ],
    "reminders": [
        ("id", "PK"),
        ("job_id", "INTEGER REFERENCES jobs(id)"),
        ("post_id", "INTEGER REFERENCES hiring_posts(id)"),
        ("title", "VARCHAR(255) NOT NULL"),
        ("reminder_type", "VARCHAR(24) NOT NULL DEFAULT 'follow_up'"),
        ("due_at", "VARCHAR(19) NOT NULL"),
        ("notes", "TEXT"),
        ("is_done", "BOOL NOT NULL DEFAULT 0"),
        ("completed_at", "VARCHAR(19)"),
        ("created_at", "VARCHAR(19) NOT NULL"),
    ],
    "schedules": [
        ("id", "PK"),
        ("name", "VARCHAR(255) NOT NULL"),
        ("kind", "VARCHAR(16) NOT NULL DEFAULT 'jobs'"),
        ("frequency", "VARCHAR(24) NOT NULL DEFAULT 'daily'"),
        ("time_of_day", "VARCHAR(5) NOT NULL DEFAULT '09:00'"),
        ("day_of_week", "INTEGER DEFAULT 0"),
        ("interval_minutes", "INTEGER DEFAULT 1440"),
        ("params_json", "LONGTEXT"),
        ("enabled", "BOOL NOT NULL DEFAULT 1"),
        ("last_run_at", "VARCHAR(19)"),
        ("next_run_at", "VARCHAR(19)"),
        ("last_run_id", "INTEGER REFERENCES scrape_runs(id)"),
        ("last_status", "VARCHAR(24)"),
        ("created_at", "VARCHAR(19) NOT NULL"),
    ],
    "tailored_docs": [
        ("id", "PK"),
        ("job_id", "INTEGER NOT NULL REFERENCES jobs(id)"),
        ("resume_id", "INTEGER REFERENCES resumes(id)"),
        ("doc_type", "VARCHAR(24) NOT NULL DEFAULT 'package'"),
        ("title", "VARCHAR(255)"),
        ("tone", "VARCHAR(24) NOT NULL DEFAULT 'professional'"),
        ("cover_letter", "LONGTEXT"),
        ("resume_summary", "LONGTEXT"),
        ("tailored_bullets_json", "LONGTEXT"),
        ("matched_skills_json", "TEXT"),
        ("missing_skills_json", "TEXT"),
        ("suggestions_json", "LONGTEXT"),
        ("ats_score", "INTEGER DEFAULT 0"),
        ("created_at", "VARCHAR(19) NOT NULL"),
        ("updated_at", "VARCHAR(19) NOT NULL"),
    ],
    "users": [
        ("id", "PK"),
        ("username", "VARCHAR(64) NOT NULL UNIQUE"),
        ("email", "VARCHAR(255) NOT NULL UNIQUE"),
        ("display_name", "VARCHAR(128)"),
        ("password_hash", "VARCHAR(255) NOT NULL"),
        ("is_owner", "BOOL NOT NULL DEFAULT 0"),
        ("db_path", "VARCHAR(1024)"),
        ("upload_dir", "VARCHAR(1024)"),
        ("profile_dir", "VARCHAR(1024)"),
        ("created_at", "VARCHAR(19) NOT NULL"),
        ("last_login_at", "VARCHAR(19)"),
    ],
    "user_sessions": [
        ("id", "PK"),
        ("token_hash", "VARCHAR(64) NOT NULL UNIQUE"),
        ("user_id", "INTEGER NOT NULL REFERENCES users(id)"),
        ("expires_at", "VARCHAR(19) NOT NULL"),
        ("created_at", "VARCHAR(19) NOT NULL"),
    ],
    "password_resets": [
        ("id", "PK"),
        ("user_id", "INTEGER NOT NULL REFERENCES users(id)"),
        ("otp_hash", "VARCHAR(64) NOT NULL"),
        ("expires_at", "VARCHAR(19) NOT NULL"),
        ("used", "BOOL NOT NULL DEFAULT 0"),
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("created_at", "VARCHAR(19) NOT NULL"),
    ],
}
TABLE_ORDER = ["resumes", "app_config", "scrape_runs", "jobs", "hiring_posts", "reminders", "schedules", "tailored_docs", "users", "user_sessions", "password_resets"]

JOB_COLUMNS = [name for name, _ in TABLES["jobs"]]
# Max lengths of the jobs VARCHAR columns (values are truncated before insert).
JOB_LENGTHS = {name: int(kind.split("(")[1].split(")")[0])
               for name, kind in TABLES["jobs"] if kind.startswith("VARCHAR")}

JOB_INDEXES = [
    ("idx_jobs_date_status_score", "scraped_date, apply_status, match_score"),
    ("idx_jobs_source_date", "source, scraped_date"),
    ("idx_jobs_title_company", "title, company"),
]

# Columns added after the first release of `jobs`: (name, SQL type). Added if missing.
JOB_MIGRATIONS = [
    ("scraped_date", "VARCHAR(10)"), ("posted_text", "VARCHAR(64)"),
    ("apply_type", "VARCHAR(64)"), ("run_id", "INTEGER"),
    ("pipeline_stage", "VARCHAR(24) NOT NULL DEFAULT 'DISCOVERED'"),
    ("follow_up_at", "VARCHAR(19)"), ("interview_at", "VARCHAR(19)"),
    ("salary_text", "VARCHAR(128)"), ("contact_person", "VARCHAR(255)"),
    ("stage_updated_at", "VARCHAR(19)"),
]

POST_COLUMNS = [name for name, _ in TABLES["hiring_posts"]]
POST_LENGTHS = {name: int(kind.split("(")[1].split(")")[0])
                for name, kind in TABLES["hiring_posts"] if kind.startswith("VARCHAR")}

# Every table's later-added columns and indexes (added on start when missing).
MIGRATIONS = {
    "jobs": JOB_MIGRATIONS,
    "scrape_runs": [("run_type", "VARCHAR(16) NOT NULL DEFAULT 'jobs'")],
}
INDEXES = {
    "jobs": JOB_INDEXES + [("idx_jobs_pipeline_stage", "pipeline_stage")],
    "hiring_posts": [
        ("idx_posts_date_status_score", "scraped_date, status, match_score"),
        ("idx_posts_contacts", "has_email, has_phone"),
    ],
    "reminders": [("idx_reminders_due", "is_done, due_at")],
    "schedules": [("idx_schedules_due", "enabled, next_run_at")],
    "tailored_docs": [("idx_tailored_job", "job_id, updated_at")],
    "user_sessions": [("idx_sessions_user", "user_id, expires_at")],
    "password_resets": [("idx_resets_user", "user_id, used, expires_at")],
}


def _column_sql(name, kind, backend):
    if kind == "PK":
        return f"{name} INTEGER PRIMARY KEY AUTOINCREMENT" if backend == "sqlite" \
            else f"{name} INT NOT NULL AUTO_INCREMENT PRIMARY KEY"
    if backend == "sqlite":
        kind = kind.replace("LONGTEXT", "TEXT").replace("FLOAT", "REAL").replace("BOOL", "INTEGER")
    else:
        kind = kind.replace("LONGTEXT", "MEDIUMTEXT").replace("FLOAT", "DOUBLE").replace("BOOL", "TINYINT(1)")
    return f"{name} {kind}"


# ============================================================
# URL / ENV
# ============================================================

def load_env_file(path=ENV_FILE):
    """Load KEY=VALUE lines from .env into os.environ (existing env vars win)."""
    path = Path(path)
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def resolve_db_url(env=None):
    """Pick the database URL from DB_URL / MYSQL_* settings, else the default SQLite file."""
    env = os.environ if env is None else env
    if env.get("DB_URL"):
        return env["DB_URL"]
    if env.get("MYSQL_HOST"):
        user = quote_plus(env.get("MYSQL_USER", "root"))
        password = quote_plus(env.get("MYSQL_PASSWORD", ""))
        host, port = env["MYSQL_HOST"], env.get("MYSQL_PORT", "3306")
        database = env.get("MYSQL_DATABASE", "jobs")
        return f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}?charset=utf8mb4"
    return f"sqlite:///{DEFAULT_SQLITE_PATH.as_posix()}"


def as_url(target):
    """A DB URL, or a plain file path (str/Path) meaning a SQLite database file."""
    target = str(target)
    return target if "://" in target else "sqlite:///" + Path(target).resolve().as_posix()


def parse_url(url):
    """'sqlite:///path' or 'mysql[+pymysql]://user:pass@host:port/db?charset=..' -> settings dict."""
    scheme = url.split("://", 1)[0].lower()
    if scheme.startswith("sqlite"):
        path = url.split("://", 1)[1].split("?", 1)[0]
        path = path[1:] if path.startswith("/") else path     # sqlite:///C:/x.db -> C:/x.db, //abs -> /abs
        return {"backend": "sqlite", "path": path or ":memory:"}
    if scheme.startswith("mysql"):
        parts = urlsplit(url)
        options = dict(parse_qsl(parts.query))
        return {"backend": "mysql", "host": parts.hostname or "localhost", "port": parts.port or 3306,
                "user": unquote_plus(parts.username or "root"), "password": unquote_plus(parts.password or ""),
                "database": parts.path.lstrip("/") or "jobs", "charset": options.get("charset", "utf8mb4")}
    raise ValueError(f"Unsupported database URL (use sqlite:/// or mysql+pymysql://): {scheme}://...")


# ============================================================
# DATABASE
# ============================================================

class Transaction:
    """Statements run on one connection and committed together."""

    def __init__(self, database, connection):
        self.database, self.connection = database, connection

    def execute(self, sql, params=()):
        """Run one statement. Returns the cursor (rowcount, lastrowid)."""
        cursor = self.connection.cursor()
        cursor.execute(self.database.sql(sql), tuple(params))
        return cursor

    def fetchall(self, sql, params=()):
        cursor = self.execute(sql, params)
        rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def fetchone(self, sql, params=()):
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None

    def scalar(self, sql, params=()):
        row = self.fetchone(sql, params)
        return next(iter(row.values())) if row else None


class Database:
    """Thread-safe access to SQLite (one shared WAL connection) or MySQL (small reconnecting pool)."""

    def __init__(self, url, pool_size=5):
        self.url = url
        self.settings = parse_url(url)
        self.backend = self.settings["backend"]
        self._lock = threading.RLock()
        self._sqlite = None
        self.pool_size = pool_size
        self._pool = queue.LifoQueue(maxsize=pool_size)
        self._created = 0
        if self.backend == "sqlite":
            path = self.settings["path"]
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._sqlite = sqlite3.connect(path, check_same_thread=False, timeout=30)
            self._sqlite.row_factory = sqlite3.Row
            if path != ":memory:":
                self._sqlite.execute("PRAGMA journal_mode=WAL")     # UI reads while a scrape writes
            self._sqlite.execute("PRAGMA foreign_keys=OFF")

    # ---------------------------------------------------------- SQL dialect helpers
    @property
    def is_mysql(self):
        return self.backend == "mysql"

    def sql(self, statement):
        """'?' placeholders -> '%s' for PyMySQL (literal % doubled)."""
        return statement.replace("%", "%%").replace("?", "%s") if self.is_mysql else statement

    @property
    def insert_ignore(self):
        return "INSERT IGNORE" if self.is_mysql else "INSERT OR IGNORE"

    # ---------------------------------------------------------- connections
    def _mysql_connect(self):
        import pymysql

        s = self.settings
        return pymysql.connect(host=s["host"], port=int(s["port"]), user=s["user"], password=s["password"],
                               database=s["database"], charset=s["charset"], autocommit=False,
                               cursorclass=pymysql.cursors.DictCursor, connect_timeout=10)

    def _checkout(self):
        try:
            connection = self._pool.get_nowait()
        except queue.Empty:
            with self._lock:
                can_create = self._created < self.pool_size
                if can_create:
                    self._created += 1
            if not can_create:
                connection = self._pool.get(timeout=30)   # wait for a free connection
            else:
                try:
                    return self._mysql_connect()
                except Exception:
                    with self._lock:
                        self._created -= 1
                    raise
        try:
            connection.ping(reconnect=True)                    # dropped by the server? reconnect
        except Exception:
            with self._lock:
                self._created -= 1
            raise
        return connection

    def _release(self, connection, broken=False):
        if broken:
            try:
                connection.close()
            finally:
                with self._lock:
                    self._created -= 1
            return
        self._pool.put_nowait(connection)

    @contextmanager
    def transaction(self):
        """Commit on success, roll back on error."""
        if not self.is_mysql:
            with self._lock:
                try:
                    yield Transaction(self, self._sqlite)
                    self._sqlite.commit()
                except BaseException:
                    self._sqlite.rollback()
                    raise
            return
        connection = self._checkout()
        broken = False
        try:
            yield Transaction(self, connection)
            connection.commit()
        except BaseException:
            try:
                connection.rollback()
            except Exception:  # noqa: BLE001 - connection lost: drop it from the pool
                broken = True
            raise
        finally:
            self._release(connection, broken)

    # ---------------------------------------------------------- one-statement shortcuts
    def execute(self, sql, params=()):
        """Run one statement in its own transaction. Returns (rowcount, lastrowid)."""
        with self.transaction() as tx:
            cursor = tx.execute(sql, params)
            return cursor.rowcount, cursor.lastrowid

    def fetchall(self, sql, params=()):
        with self.transaction() as tx:
            return tx.fetchall(sql, params)

    def fetchone(self, sql, params=()):
        with self.transaction() as tx:
            return tx.fetchone(sql, params)

    def scalar(self, sql, params=()):
        with self.transaction() as tx:
            return tx.scalar(sql, params)

    # ---------------------------------------------------------- introspection
    def tables(self):
        if self.is_mysql:
            return {next(iter(r.values())) for r in self.fetchall("SHOW TABLES")}
        return {r["name"] for r in self.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")}

    def columns(self, table):
        if self.is_mysql:
            return {r["Field"] for r in self.fetchall(f"SHOW COLUMNS FROM {table}")}
        return {r["name"] for r in self.fetchall(f"PRAGMA table_info({table})")}

    def indexes(self, table):
        if self.is_mysql:
            return {r["Key_name"] for r in self.fetchall(f"SHOW INDEX FROM {table}")}
        return {r["name"] for r in self.fetchall(f"PRAGMA index_list({table})")}

    def display_url(self):
        if not self.is_mysql:
            return self.settings["path"]
        s = self.settings
        return f"mysql://{s['user']}:***@{s['host']}:{s['port']}/{s['database']}"

    def close(self):
        if self._sqlite is not None:
            self._sqlite.close()
        while True:
            try:
                self._pool.get_nowait().close()
            except queue.Empty:
                break

    def __repr__(self):
        return f"Database({self.backend}: {self.display_url()})"


# ============================================================
# ENGINE (kept name: storage functions take it as `engine` / `conn`)
# ============================================================

def make_engine(url):
    """A Database for a URL (MySQL connections are opened lazily, on first use)."""
    return Database(url)


def backend_name(engine):
    return "MySQL" if engine.is_mysql else "SQLite"


def describe(engine):
    """Backend info for the UI (password hidden) + a live health check."""
    try:
        engine.scalar("SELECT 1")
        healthy, error = True, None
    except Exception as exc:  # noqa: BLE001 - reported to the UI
        healthy, error = False, str(exc)
    return {"backend": backend_name(engine), "url": engine.display_url(), "healthy": healthy, "error": error}


# ============================================================
# SCHEMA + MIGRATION
# ============================================================

def create_schema(engine):
    """Create missing tables/columns/indexes. Safe to run on every start; keeps existing rows."""
    suffix = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4" if engine.is_mysql else ""
    with engine.transaction() as tx:
        for table in TABLE_ORDER:
            columns = ", ".join(_column_sql(name, kind, engine.backend) for name, kind in TABLES[table])
            tx.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns}){suffix}")
    for table, migrations in MIGRATIONS.items():
        existing = engine.columns(table)
        with engine.transaction() as tx:
            for name, col_type in migrations:
                if name not in existing:
                    tx.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")
    with engine.transaction() as tx:
        tx.execute("UPDATE jobs SET scraped_date = substr(scraped_at, 1, 10) WHERE scraped_date IS NULL")
        tx.execute("UPDATE jobs SET pipeline_stage = 'APPLIED' WHERE apply_status = 'APPLIED' "
                   "AND (pipeline_stage IS NULL OR pipeline_stage = 'DISCOVERED')")
        # Rows saved before FILTERED existed: untouched (NEW) but not relevant -> FILTERED.
        tx.execute(
            "UPDATE jobs SET apply_status = 'FILTERED' WHERE apply_status = 'NEW' AND NOT ("
            "COALESCE(experience_decision, '') IN ('SCRAPE_ELIGIBLE', 'REVIEW_UNKNOWN') "
            "AND COALESCE(resume_fit, '') IN ('STRONG_MATCH', 'GOOD_MATCH'))")
    for table, indexes in INDEXES.items():
        existing_indexes = engine.indexes(table)
        with engine.transaction() as tx:
            for name, columns in indexes:
                if name not in existing_indexes:
                    tx.execute(f"CREATE INDEX {name} ON {table} ({columns})")


def get_engine(url=None):
    """Shared, schema-ready Database for a URL or SQLite file path (default: resolved from env/.env)."""
    if url is None:
        load_env_file()
        url = resolve_db_url()
    return _cached_engine(as_url(url))


@lru_cache(maxsize=8)
def _cached_engine(url):
    engine = make_engine(url)
    create_schema(engine)
    return engine
