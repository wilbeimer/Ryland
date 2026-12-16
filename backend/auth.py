import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.db import (
    apply_password_reset,
    confirm_verification,
    delete_session_hash,
    get_user_by_session_hash,
    has_recent_unused_password_reset,
    insert_session,
    replace_password_reset_token,
    replace_verification_token,
)
from backend.models import User
from backend.passwords import hash_password, hash_token

bearer_scheme = HTTPBearer(auto_error=False)
INVITE_CODE_DETAIL = "A valid invite code is required"
_VERIFICATION_TTL = timedelta(hours=24)
_RESET_TTL = timedelta(hours=1)
_RESET_COOLDOWN = timedelta(seconds=60)
_SESSION_TTL = timedelta(days=14)


def _public_base() -> str:
    base = os.getenv("APP_PUBLIC_URL", "http://localhost:5173").strip().rstrip("/")
    return base or "http://localhost:5173"


def enforce_invite_code(provided: str | None) -> None:
    """Reject sign-up when ``RYLAND_INVITE_CODE`` is set and does not match.

    Unset or blank leaves sign-up open. Comparison is constant-time.
    """
    expected = os.getenv("RYLAND_INVITE_CODE", "").strip()
    if not expected:
        return
    candidate = (provided or "").strip()
    if secrets.compare_digest(candidate.encode(), expected.encode()):
        return
    raise HTTPException(status_code=403, detail=INVITE_CODE_DETAIL)


def verification_link(token: str) -> str:
    return f"{_public_base()}/verify-email?{urlencode({'token': token})}"


def password_reset_link(token: str) -> str:
    return f"{_public_base()}/reset-password?{urlencode({'token': token})}"


def issue_verification_token(user_id: UUID) -> str:
    token = secrets.token_urlsafe(32)
    expires_at = (datetime.now(UTC) + _VERIFICATION_TTL).isoformat()
    replace_verification_token(user_id, hash_token(token), expires_at)
    return token


def confirm_email_token(token: str) -> bool:
    return confirm_verification(hash_token(token), datetime.now(UTC).isoformat())


def issue_password_reset_token(user_id: UUID) -> str | None:
    """Issue a reset token, or return None during the one-minute cooldown.

    A repeat inside that window must not replace the live token or send mail.
    """
    now = datetime.now(UTC)
    expires_after = (now - _RESET_COOLDOWN + _RESET_TTL).isoformat()
    if has_recent_unused_password_reset(user_id, expires_after):
        return None
    token = secrets.token_urlsafe(32)
    expires_at = (now + _RESET_TTL).isoformat()
    replace_password_reset_token(user_id, hash_token(token), expires_at)
    return token


def reset_password_with_token(token: str, password: str) -> bool:
    return apply_password_reset(
        hash_token(token),
        hash_password(password),
        datetime.now(UTC).isoformat(),
    )


def start_session(user_id: UUID) -> str:
    token = secrets.token_urlsafe(32)
    expires_at = (datetime.now(UTC) + _SESSION_TTL).isoformat()
    insert_session(user_id, hash_token(token), expires_at)
    return token


def end_session(token: str) -> None:
    delete_session_hash(hash_token(token))


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> User:
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="Sign in required")
    user = get_user_by_session_hash(hash_token(credentials.credentials))
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in required")
    if not user.email_verified:
        raise HTTPException(
            status_code=403, detail="Confirm your email before continuing"
        )
    return user
