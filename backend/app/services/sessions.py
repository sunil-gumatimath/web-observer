"""Opaque database-backed user session tokens.

Session tokens are hashed with an HKDF-derived HMAC-SHA256 purpose key
(domain-separated from Fernet and API-key hashes) before persistence so a
database dump cannot be replayed as live session cookies.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, UserSession
from app.services.crypto import derive_purpose_key

_V2_PREFIX = "v2$"
_SESSION_PURPOSE = b"web-observer:hmac:user-sessions:v2"


def hash_session_token(raw: str, *, secret_key: str | None = None) -> str:
    purpose_key = derive_purpose_key(_SESSION_PURPOSE, secret_key=secret_key)
    digest = hmac.new(purpose_key, raw.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{_V2_PREFIX}{digest}"


def candidate_session_hashes(raw: str) -> list[str]:
    settings = get_settings()
    candidates = [hash_session_token(raw)]
    prev = (settings.previous_secret_key or "").strip()
    if prev and prev != settings.secret_key:
        candidates.append(hash_session_token(raw, secret_key=prev))
    return candidates


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def create_session(
    db: Session,
    user_id: uuid.UUID,
    *,
    ttl_days: int = 14,
) -> tuple[UserSession, str]:
    raw = f"wos_{secrets.token_urlsafe(32)}"
    days = max(1, int(ttl_days))
    expires_at = datetime.now(UTC) + timedelta(days=days)
    row = UserSession(
        user_id=user_id,
        token_hash=hash_session_token(raw),
        expires_at=expires_at,
    )
    db.add(row)
    db.flush()
    return row, raw


def lookup_session(db: Session, raw: str | None) -> tuple[UserSession, User] | None:
    if not raw or not raw.startswith("wos_"):
        return None
    row = db.scalar(
        select(UserSession).where(
            UserSession.token_hash.in_(candidate_session_hashes(raw)),
            UserSession.revoked_at.is_(None),
        )
    )
    if row is None:
        return None
    if _as_utc(row.expires_at) <= datetime.now(UTC):
        return None
    user = db.get(User, row.user_id)
    if user is None:
        return None
    return row, user


def revoke_session_by_token(db: Session, raw: str | None) -> bool:
    if not raw or not raw.startswith("wos_"):
        return False
    row = db.scalar(
        select(UserSession).where(
            UserSession.token_hash.in_(candidate_session_hashes(raw)),
            UserSession.revoked_at.is_(None),
        )
    )
    if row is None:
        return False
    row.revoked_at = datetime.now(UTC)
    db.flush()
    return True
