"""Opaque database-backed user session tokens.

Session tokens are hashed with an HKDF-derived HMAC-SHA256 purpose key
(domain-separated from Fernet and API-key hashes) before persistence so a
database dump cannot be replayed as live session cookies.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, UserSession
from app.services.crypto import derive_purpose_key

_V2_PREFIX = "v2$"
_SESSION_PURPOSE = b"web-observer:hmac:user-sessions:v2"

# Short-TTL in-process cache mapping SHA-256(raw_token) -> (expires_monotonic, user_id).
# Used ONLY by the rate-limit middleware so SlowAPI keys on user:<uid> without
# opening a second DB session / Neon round-trip per request. Authorization
# dependencies ALWAYS hit the live DB.
_RL_CACHE_TTL_SECONDS = 15.0
_RL_CACHE_MAX_ENTRIES = 1024
_rl_cache: OrderedDict[str, tuple[float, uuid.UUID]] = OrderedDict()
_rl_cache_lock = threading.Lock()


def _rl_cache_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def get_cached_rate_limit_user_id(raw: str | None) -> uuid.UUID | None:
    if not raw or not raw.startswith("wos_"):
        return None
    key = _rl_cache_key(raw)
    now = time.monotonic()
    with _rl_cache_lock:
        entry = _rl_cache.get(key)
        if entry is None:
            return None
        expires_at, user_id = entry
        if expires_at <= now:
            _rl_cache.pop(key, None)
            return None
        _rl_cache.move_to_end(key)
        return user_id


def cache_rate_limit_user_id(raw: str | None, user_id: uuid.UUID) -> None:
    if not raw or not raw.startswith("wos_"):
        return
    key = _rl_cache_key(raw)
    expires_at = time.monotonic() + _RL_CACHE_TTL_SECONDS
    with _rl_cache_lock:
        _rl_cache[key] = (expires_at, user_id)
        _rl_cache.move_to_end(key)
        while len(_rl_cache) > _RL_CACHE_MAX_ENTRIES:
            _rl_cache.popitem(last=False)


def evict_rate_limit_user_id(raw: str | None) -> None:
    if not raw:
        return
    key = _rl_cache_key(raw)
    with _rl_cache_lock:
        _rl_cache.pop(key, None)


def evict_rate_limit_entries_for_user(user_id: uuid.UUID) -> int:
    """Drop all cached rate-limit entries attributed to ``user_id``."""
    with _rl_cache_lock:
        stale = [key for key, (_exp, uid) in _rl_cache.items() if uid == user_id]
        for key in stale:
            _rl_cache.pop(key, None)
        return len(stale)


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
    result = db.execute(
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(
            UserSession.token_hash.in_(candidate_session_hashes(raw)),
            UserSession.revoked_at.is_(None),
        )
    ).first()
    if result is None:
        return None
    row, user = result
    if _as_utc(row.expires_at) <= datetime.now(UTC):
        return None
    return row, user


def revoke_session_by_token(db: Session, raw: str | None) -> bool:
    evict_rate_limit_user_id(raw)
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
