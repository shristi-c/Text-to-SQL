import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from threading import Lock

from fastapi import HTTPException, Request
from sqlalchemy import text

from backend.app.database import engine


SESSION_COOKIE = "t2sql_session"
SESSION_DAYS = 14
_auth_schema_lock = Lock()
_auth_schema_ready = False


def ensure_auth_tables():
    global _auth_schema_ready
    if _auth_schema_ready:
        return
    with _auth_schema_lock:
        if _auth_schema_ready:
            return
        _ensure_auth_tables_once()
        _auth_schema_ready = True


def _ensure_auth_tables_once():
    from backend.app.dataset_service import _ensure_registry

    _ensure_registry()
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(8675309, 3)"))
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS app"))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS app.users (
                id UUID PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS app.auth_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id UUID NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))
        connection.execute(text("CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON app.auth_sessions(user_id)"))
        connection.execute(text("ALTER TABLE app.datasets ADD COLUMN IF NOT EXISTS owner_id UUID"))
        connection.execute(text("""
            DO $$ BEGIN
                ALTER TABLE app.datasets
                ADD CONSTRAINT fk_datasets_owner
                FOREIGN KEY (owner_id) REFERENCES app.users(id) ON DELETE CASCADE;
            EXCEPTION WHEN duplicate_object THEN NULL;
            END $$
        """))


def _hash_password(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1).hex()


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def register_user(email, password):
    ensure_auth_tables()
    email = (email or "").strip().lower()
    if len(email) > 254 or "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        raise ValueError("Enter a valid email address.")
    if len(password or "") < 10 or len(password) > 256:
        raise ValueError("Password must be 10–256 characters long.")
    salt = secrets.token_bytes(16)
    user_id = uuid.uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO app.users (id, email, password_hash)
                VALUES (:id, :email, :password_hash)
            """), {
                "id": str(user_id),
                "email": email,
                "password_hash": f"scrypt${salt.hex()}${_hash_password(password, salt)}",
            })
    except Exception as exc:
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise ValueError("An account with this email already exists.") from exc
        raise
    return {"id": str(user_id), "email": email}


def authenticate_user(email, password):
    if not isinstance(password, str) or len(password) > 256:
        return None
    ensure_auth_tables()
    email = (email or "").strip().lower()
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT id, email, password_hash FROM app.users WHERE email = :email
        """), {"email": email}).mappings().first()
    if not row:
        return None
    try:
        scheme, salt_hex, stored_hash = row["password_hash"].split("$", 2)
        salt = bytes.fromhex(salt_hex)
    except (AttributeError, ValueError):
        return None
    if scheme != "scrypt" or not hmac.compare_digest(_hash_password(password or "", salt), stored_hash):
        return None
    return {"id": str(row["id"]), "email": row["email"]}


def create_session(user_id):
    token = secrets.token_urlsafe(48)
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO app.auth_sessions (token_hash, user_id, expires_at)
            VALUES (:token_hash, :user_id, :expires_at)
        """), {
            "token_hash": _token_hash(token),
            "user_id": user_id,
            "expires_at": datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS),
        })
    return token


def set_session_cookie(response, request, token):
    is_https = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip() == "https"
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=is_https,
        samesite="none" if is_https else "lax",
        max_age=SESSION_DAYS * 24 * 60 * 60,
        path="/",
    )


def get_current_user(request: Request, required=True):
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        if required:
            raise HTTPException(status_code=401, detail="Sign in to access your datasets.")
        return None
    ensure_auth_tables()
    with engine.begin() as connection:
        row = connection.execute(text("""
            SELECT u.id, u.email FROM app.auth_sessions s
            JOIN app.users u ON u.id = s.user_id
            WHERE s.token_hash = :token_hash AND s.expires_at > now()
        """), {"token_hash": _token_hash(token)}).mappings().first()
        if not row:
            connection.execute(text("DELETE FROM app.auth_sessions WHERE token_hash = :token_hash"), {"token_hash": _token_hash(token)})
    if not row:
        if required:
            raise HTTPException(status_code=401, detail="Your session expired. Sign in again.")
        return None
    return {"id": str(row["id"]), "email": row["email"]}


def end_session(request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        ensure_auth_tables()
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM app.auth_sessions WHERE token_hash = :token_hash"), {"token_hash": _token_hash(token)})
