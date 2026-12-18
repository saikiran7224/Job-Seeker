"""User authentication, password hashing, session tokens, and per-user isolated workspace provisioning."""

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import db, storage

COOKIE_NAME = "js_session"
_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,40}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ITERATIONS = 200_000


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _expires_at(days=30):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def hash_password(password):
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
    if not isinstance(password, str) or len(password) < 6:
        raise ValueError("Password must be at least 6 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password, stored_hash):
    """Constant-time verification of a plaintext password against its stored hash."""
    try:
        algo, iters_s, salt_hex, digest_hex = str(stored_hash or "").split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256",
            str(password or "").encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iters_s),
        )
        return hmac.compare_digest(candidate.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _token_hash(raw_token):
    return hashlib.sha256(str(raw_token or "").encode("utf-8")).hexdigest()


def _public_user(row):
    if not row:
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"],
        "display_name": row.get("display_name") or row["username"],
        "is_owner": bool(row.get("is_owner")),
        "db_path": row.get("db_path"),
        "upload_dir": row.get("upload_dir"),
        "profile_dir": row.get("profile_dir"),
        "created_at": row.get("created_at"),
        "last_login_at": row.get("last_login_at"),
    }


def has_users(engine):
    return int(engine.scalar("SELECT COUNT(*) FROM users") or 0) > 0


def has_existing_workspace_data(engine):
    """True when the primary DB already contains jobs, resumes, or hiring posts."""
    for table in ("jobs", "resumes", "hiring_posts"):
        if int(engine.scalar(f"SELECT COUNT(*) FROM {table}") or 0) > 0:
            return True
    return False


def get_user(engine, user_id):
    return _public_user(engine.fetchone("SELECT * FROM users WHERE id = ?", (user_id,)))


def list_users(engine):
    return [_public_user(r) for r in engine.fetchall("SELECT * FROM users ORDER BY id ASC")]


def default_users_root(primary_engine, upload_root=None):
    if primary_engine.url.startswith("sqlite:///"):
        db_file = Path(primary_engine.url[len("sqlite:///"):])
        if db_file.name != ":memory:" and str(db_file) != "":
            return db_file.resolve().parent / "users"
    if upload_root:
        return Path(upload_root).resolve().parent / "users"
    return db.BASE_DIR / "output" / "users"


def register_user(primary_engine, username, email, password, display_name="", users_root=None):
    """Create a user account.

    - First registered user becomes the workspace Owner and keeps all existing primary data.
    - Subsequent users receive completely separate DB, uploads, and browser-profile paths.
    """
    uname = (username or "").strip()
    mail = (email or "").strip().lower()
    dname = (display_name or "").strip() or uname
    if not _USERNAME_RE.match(uname):
        raise ValueError("Username must be 3-40 characters (letters, numbers, ., _, -)")
    if not _EMAIL_RE.match(mail):
        raise ValueError("Enter a valid email address")
    pw_hash = hash_password(password)

    existing_u = primary_engine.fetchone("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (uname,))
    if existing_u:
        raise ValueError("Username is already registered")
    existing_e = primary_engine.fetchone("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (mail,))
    if existing_e:
        raise ValueError("Email is already registered")

    now = _now()
    is_first = not has_users(primary_engine)
    with primary_engine.transaction() as tx:
        cur = tx.execute(
            "INSERT INTO users (username, email, display_name, password_hash, is_owner, created_at, last_login_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (uname, mail, dname, pw_hash, 1 if is_first else 0, now, now),
        )
        uid = cur.lastrowid
        if not is_first:
            root = Path(users_root) if users_root else default_users_root(primary_engine)
            udir = root / f"user_{uid}"
            user_db = udir / "jobs.db"
            user_up = udir / "uploads"
            user_prof = udir / "browser_profile"
            udir.mkdir(parents=True, exist_ok=True)
            user_up.mkdir(parents=True, exist_ok=True)
            user_prof.mkdir(parents=True, exist_ok=True)
            tx.execute(
                "UPDATE users SET db_path = ?, upload_dir = ?, profile_dir = ? WHERE id = ?",
                (str(user_db), str(user_up), str(user_prof), uid),
            )
            user_eng = storage.connect(f"sqlite:///{user_db.as_posix()}", seed=False)
            storage.seed_defaults(user_eng, resume_path=None, seed_profile=False)

    return get_user(primary_engine, uid)


def authenticate_user(primary_engine, login, password):
    """Verify username/email + password; return public user dict or None."""
    ident = (login or "").strip()
    if not ident or not password:
        return None
    row = primary_engine.fetchone(
        "SELECT * FROM users WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)",
        (ident, ident),
    )
    if not row or not verify_password(password, row["password_hash"]):
        return None
    with primary_engine.transaction() as tx:
        tx.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_now(), row["id"]))
    return get_user(primary_engine, row["id"])


def create_session(primary_engine, user_id, ttl_days=30):
    """Create a cryptographically random session token and store its SHA-256 hash."""
    raw_token = secrets.token_urlsafe(32)
    with primary_engine.transaction() as tx:
        tx.execute(
            "INSERT INTO user_sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (_token_hash(raw_token), user_id, _expires_at(ttl_days), _now()),
        )
    return raw_token


def get_user_by_token(primary_engine, raw_token):
    """Resolve an active session token to its user dict, or None if invalid/expired."""
    if not raw_token:
        return None
    sess = primary_engine.fetchone(
        "SELECT * FROM user_sessions WHERE token_hash = ?",
        (_token_hash(raw_token),),
    )
    if not sess:
        return None
    if sess["expires_at"] < _now():
        delete_session(primary_engine, raw_token)
        return None
    return get_user(primary_engine, sess["user_id"])


def delete_session(primary_engine, raw_token):
    if not raw_token:
        return
    with primary_engine.transaction() as tx:
        tx.execute("DELETE FROM user_sessions WHERE token_hash = ?", (_token_hash(raw_token),))
