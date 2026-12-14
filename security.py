"""Password hashing, JWT issuance/verification, and role dependencies."""
from collections.abc import Callable
import os
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError
from sqlalchemy.orm import Session

from db import DB_INT_MAX, get_db
from models import User

load_dotenv()

_DEV_FALLBACK_JWT_SECRET = "seatdesk-dev-secret-key-at-least-32-chars"
_LOCAL_ENVS = {"", "dev", "development", "local", "test"}
MAX_JWT_EXPIRE_MINUTES = 7 * 24 * 60


def _resolve_jwt_secret() -> str:
    env_name = (
        (os.getenv("SEATDESK_ENV") or "").strip()
        or (os.getenv("APP_ENV") or "").strip()
        or (os.getenv("ENVIRONMENT") or "").strip()
    ).lower()
    db_url = (os.getenv("DATABASE_URL") or "sqlite:///./seatdesk.db").strip().lower()
    is_local_env = env_name in _LOCAL_ENVS
    is_local_demo = is_local_env and db_url.startswith("sqlite")
    configured = (os.getenv("JWT_SECRET") or "").strip()
    if is_local_demo:
        if configured and len(configured.encode("utf-8")) < 32:
            raise RuntimeError("JWT_SECRET must be at least 32 bytes")
        if configured:
            return configured
        # Allow a stable development fallback across local demo/test workers.
        return _DEV_FALLBACK_JWT_SECRET
    if (
        configured
        and len(configured.encode("utf-8")) >= 32
        and (is_local_env or configured != _DEV_FALLBACK_JWT_SECRET)
    ):
        return configured
    raise RuntimeError("JWT_SECRET must be set to a private >=32-byte secret when running in production or without a local >=32-byte key")


JWT_SECRET = _resolve_jwt_secret()


def _parse_jwt_expire_minutes(value: str | None) -> int:
    """Validate the configured access-token lifetime in minutes."""
    try:
        minutes = int(value or "60")
    except ValueError as exc:
        raise RuntimeError(
            f"JWT_EXPIRE_MINUTES must be an integer from 1 to {MAX_JWT_EXPIRE_MINUTES}"
        ) from exc
    if not 1 <= minutes <= MAX_JWT_EXPIRE_MINUTES:
        raise RuntimeError(
            f"JWT_EXPIRE_MINUTES must be from 1 to {MAX_JWT_EXPIRE_MINUTES}"
        )
    return minutes


JWT_EXPIRE_MINUTES = _parse_jwt_expire_minutes(os.getenv("JWT_EXPIRE_MINUTES"))
JWT_ALGORITHM = "HS256"
DUMMY_PASSWORD_HASH = "$2b$12$Cxgfrn7M.AaB8HL8Ity93ujGJfjNGwwxC2Ewp1Rs/Cltm3X5.folK"

bearer_scheme = HTTPBearer(auto_error=True)


def hash_password(password: str) -> str:
    """Hash a password with bcrypt after enforcing the 72-byte limit."""
    if len(password) > 72:
        raise ValueError("Password must be at most 72 bytes")
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Password must be valid UTF-8") from exc
    if len(encoded) > 72:
        raise ValueError("Password must be at most 72 bytes")
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against a stored bcrypt hash safely."""
    if len(password) > 72:
        return False
    try:
        encoded = password.encode("utf-8")
        hash_bytes = password_hash.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if len(encoded) > 72:
        return False
    return bcrypt.checkpw(encoded, hash_bytes)


def create_access_token(user_id: int, role: str) -> str:
    """Sign an HS256 JWT with string sub, role, and wall-clock UTC expiry."""
    exp = datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRE_MINUTES)
    payload = {"sub": str(user_id), "role": role, "exp": exp}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Decode Bearer JWT and return the authenticated User ORM row."""
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
    )
    try:
        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET,
            algorithms=[JWT_ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
        sub = payload["sub"]
    except (InvalidTokenError, KeyError, TypeError) as exc:
        raise unauthorized from exc

    if (
        not isinstance(sub, str)
        or not sub.isascii()
        or not sub.isdigit()
        or sub.startswith("0")
        or len(sub) > len(str(DB_INT_MAX))
    ):
        raise unauthorized
    try:
        user_id = int(sub)
    except ValueError as exc:
        raise unauthorized from exc
    if user_id < 1 or user_id > DB_INT_MAX:
        raise unauthorized
    user = db.get(User, user_id)
    if user is None:
        raise unauthorized
    return user


def require_roles(*roles: str) -> Callable[[User], User]:
    """Build a FastAPI dependency enforcing that the user has one of `roles`."""
    def _role_guard(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return current_user

    return _role_guard
