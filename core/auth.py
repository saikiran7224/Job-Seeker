"""User authentication, password hashing, session tokens, and per-user isolated workspace provisioning."""

import hashlib
import hmac
import os
import re
import secrets
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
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


def list_users_with_activity(primary_engine):
    """Owner view: list all registered accounts with their active session count (never returns hashes/tokens)."""
    now = _now()
    rows = primary_engine.fetchall(
        "SELECT u.id, u.username, u.email, u.display_name, u.is_owner, u.created_at, u.last_login_at, "
        "COUNT(s.id) AS active_sessions "
        "FROM users u "
        "LEFT JOIN user_sessions s ON s.user_id = u.id AND s.expires_at >= ? "
        "GROUP BY u.id ORDER BY u.id ASC",
        (now,),
    )
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "username": r["username"],
            "email": r["email"],
            "display_name": r.get("display_name") or r["username"],
            "is_owner": bool(r.get("is_owner")),
            "created_at": r.get("created_at"),
            "last_login_at": r.get("last_login_at"),
            "active_sessions": int(r.get("active_sessions") or 0),
        })
    return out


def revoke_user_sessions(primary_engine, user_id):
    """Force sign-out all active sessions for `user_id`."""
    with primary_engine.transaction() as tx:
        cur = tx.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        return cur.rowcount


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


def _otp_hash(user_id, otp):
    return _token_hash(f"reset:{user_id}:{str(otp or '').strip()}")


def _mask_email(email):
    email = str(email or "")
    if "@" not in email:
        return email
    local, dom = email.split("@", 1)
    if len(local) <= 2:
        return f"{local[:1]}***@{dom}"
    return f"{local[0]}***{local[-1]}@{dom}"


def send_otp_email(to_email, otp_code, display_name=""):
    """Send a 6-digit password reset OTP using SMTP_* env/.env settings.

    Returns 'email' if dispatched over SMTP, or 'console' when SMTP isn't configured locally.
    """
    db.load_env_file()
    host = (os.environ.get("SMTP_HOST") or "").strip()
    user = (os.environ.get("SMTP_USER") or "").strip()
    password = (os.environ.get("SMTP_PASS") or "").strip()
    if not (host and user and password):
        print(f"\n[auth] Password reset OTP for {to_email}: {otp_code} (valid 10 minutes)\n", flush=True)
        return "console"

    port = int(os.environ.get("SMTP_PORT") or "587")
    sender = (os.environ.get("SMTP_FROM") or user).strip()
    msg = EmailMessage()
    msg["Subject"] = "Job Seeker — Your Password Reset OTP"
    msg["From"] = sender
    msg["To"] = to_email
    greeting = f"Hi {display_name}," if display_name else "Hi,"
    msg.set_content(
        f"{greeting}\n\n"
        f"Your one-time password (OTP) to reset your Job Seeker password is:\n\n"
        f"    {otp_code}\n\n"
        f"This code expires in 10 minutes. If you did not request a reset, ignore this email."
    )
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as server:
                server.starttls()
                server.login(user, password)
                server.send_message(msg)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Could not send OTP email via {host}:{port}: {exc}") from exc
    return "email"


def request_password_reset(primary_engine, login_or_email, send_email=None):
    """Create a 10-minute 6-digit OTP for the matching user and deliver it to their registered email."""
    ident = (login_or_email or "").strip()
    if not ident:
        raise ValueError("Enter your registered email or username")
    row = primary_engine.fetchone(
        "SELECT * FROM users WHERE LOWER(email) = LOWER(?) OR LOWER(username) = LOWER(?)",
        (ident, ident),
    )
    if not row:
        raise ValueError("No account found with that email or username")
    otp = f"{secrets.randbelow(900000) + 100000}"
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    with primary_engine.transaction() as tx:
        tx.execute("UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0", (row["id"],))
        tx.execute(
            "INSERT INTO password_resets (user_id, otp_hash, expires_at, used, attempts, created_at) "
            "VALUES (?, ?, ?, 0, 0, ?)",
            (row["id"], _otp_hash(row["id"], otp), expires, _now()),
        )
    delivery = (send_email or send_otp_email)(row["email"], otp, row.get("display_name") or row["username"])
    return {
        "sent": True,
        "masked_email": _mask_email(row["email"]),
        "delivery": delivery,
    }


def reset_password_with_otp(primary_engine, login_or_email, otp, new_password):
    """Verify the 6-digit OTP and set a new password, signing out older sessions."""
    ident = (login_or_email or "").strip()
    otp_clean = re.sub(r"\s+", "", str(otp or ""))
    if not ident:
        raise ValueError("Enter your registered email or username")
    if not re.fullmatch(r"\d{6}", otp_clean):
        raise ValueError("Enter the 6-digit OTP code")
    new_hash = hash_password(new_password)

    user = primary_engine.fetchone(
        "SELECT * FROM users WHERE LOWER(email) = LOWER(?) OR LOWER(username) = LOWER(?)",
        (ident, ident),
    )
    if not user:
        raise ValueError("No account found with that email or username")

    reset_row = primary_engine.fetchone(
        "SELECT * FROM password_resets WHERE user_id = ? AND used = 0 ORDER BY id DESC LIMIT 1",
        (user["id"],),
    )
    if not reset_row:
        raise ValueError("No active OTP found. Request a new OTP first.")
    if reset_row["expires_at"] < _now():
        with primary_engine.transaction() as tx:
            tx.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (reset_row["id"],))
        raise ValueError("OTP has expired. Request a new OTP.")
    if int(reset_row.get("attempts") or 0) >= 5:
        with primary_engine.transaction() as tx:
            tx.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (reset_row["id"],))
        raise ValueError("Too many wrong OTP attempts. Request a new OTP.")

    if not hmac.compare_digest(_otp_hash(user["id"], otp_clean), reset_row["otp_hash"]):
        with primary_engine.transaction() as tx:
            tx.execute("UPDATE password_resets SET attempts = attempts + 1 WHERE id = ?", (reset_row["id"],))
        raise ValueError("Incorrect OTP code")

    with primary_engine.transaction() as tx:
        tx.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user["id"]))
        tx.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (reset_row["id"],))
        tx.execute("DELETE FROM user_sessions WHERE user_id = ?", (user["id"],))
    return True
