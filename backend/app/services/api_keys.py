"""API key generation and verification.

Key hashes use an HKDF-derived purpose key (domain-separated from the Fernet
key), persisted with a ``v2$`` scheme prefix on new writes. Legacy rows
(undecorated HMAC-over-SECRET_KEY digests) keep verifying so existing keys
are unaffected; ``lookup_api_key`` therefore matches against both schemes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ApiKey, User, Workspace
from app.services.crypto import derive_purpose_key

_V2_PREFIX = "v2$"
_API_KEY_PURPOSE = b"web-observer:hmac:api-keys:v2"


def _v2_hash_key(raw: str, *, secret_key: str | None = None) -> str:
    purpose_key = derive_purpose_key(_API_KEY_PURPOSE, secret_key=secret_key)
    return f"{_V2_PREFIX}{hmac.new(purpose_key, raw.encode('utf-8'), hashlib.sha256).hexdigest()}"


def _v1_hash_key(raw: str, *, secret_key: str | None = None) -> str:
    resolved = get_settings().secret_key if secret_key is None else secret_key
    return hmac.new(
        resolved.encode("utf-8"),
        raw.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _hash_key(raw: str) -> str:
    """Hash a *new* key with the current (v2) scheme."""
    return _v2_hash_key(raw)


def _candidate_hashes(raw: str) -> list[str]:
    candidates = [_v2_hash_key(raw), _v1_hash_key(raw)]
    prev = (get_settings().previous_secret_key or "").strip()
    if prev and prev != get_settings().secret_key:
        candidates.extend([_v2_hash_key(raw, secret_key=prev), _v1_hash_key(raw, secret_key=prev)])
    return candidates


def create_api_key(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    name: str,
    created_by: uuid.UUID | None,
    role: str = "admin",
) -> tuple[ApiKey, str]:
    raw = f"mtw_{secrets.token_urlsafe(32)}"
    prefix = raw[:12]
    row = ApiKey(
        workspace_id=workspace_id,
        name=name,
        key_prefix=prefix,
        key_hash=_hash_key(raw),
        created_by_user_id=created_by,
        role=role,
    )
    db.add(row)
    db.flush()
    return row, raw


def lookup_api_key(db: Session, raw: str) -> tuple[ApiKey, Workspace, User | None] | None:
    if not raw.startswith("mtw_"):
        return None
    # Candidate hashes cover the current (v2, HKDF-derived) scheme, legacy
    # SECRET_KEY-HMAC, and optional PREVIOUS_SECRET_KEY during key rotation.
    row = db.scalar(
        select(ApiKey).where(
            ApiKey.key_hash.in_(_candidate_hashes(raw)),
            ApiKey.revoked_at.is_(None),
        )
    )
    if row is None:
        return None
    ws = db.get(Workspace, row.workspace_id)
    if ws is None:
        return None
    user = db.get(User, row.created_by_user_id) if row.created_by_user_id else None
    row.last_used_at = datetime.now(UTC)
    return row, ws, user


def revoke_api_key(db: Session, key: ApiKey) -> None:
    key.revoked_at = datetime.now(UTC)
