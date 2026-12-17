"""Authentication and workspace authorization.

Modes:
1. Clerk JWT (`Authorization: Bearer <token>`) when CLERK_JWKS_URL + CLERK_ISSUER set
2. Internal token (`X-Internal-Token`) for local/dev and smoke tests
"""

from __future__ import annotations

import hmac
import logging
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import BackgroundTasks, Depends, Header, HTTPException, Request, status
from jwt import PyJWKClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.models import ApiKey, User, Workspace, WorkspaceMember

logger = logging.getLogger(__name__)

_jwks_client: PyJWKClient | None = None
_jwks_client_url: str | None = None
_NEGATIVE_KID_CACHE_MAX = 256
_NEGATIVE_KID_TTL_SECONDS = 30.0
_negative_kid_lock = threading.Lock()
_negative_kid_cache: OrderedDict[tuple[str, str | None], float] = OrderedDict()
_MAX_BEARER_JWT_CHARS = 8192


@dataclass
class AuthPrincipal:
    """Authenticated caller."""

    user: User | None
    is_internal: bool
    clerk_user_id: str | None = None
    email: str | None = None
    api_key_workspace_id: uuid.UUID | None = None
    role_hint: str | None = None  # from membership when scoped
    api_key_id: uuid.UUID | None = None
    api_key_user_id: uuid.UUID | None = None

    @property
    def user_id(self) -> uuid.UUID | None:
        return self.user.id if self.user else None


def clerk_configured(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return bool(settings.clerk_jwks_url and settings.clerk_issuer)


def _get_jwks_client(settings: Settings) -> PyJWKClient:
    global _jwks_client, _jwks_client_url
    assert settings.clerk_jwks_url
    if _jwks_client is None or _jwks_client_url != settings.clerk_jwks_url:
        from app.security.ssl_context import get_ssl_context

        _jwks_client = PyJWKClient(
            settings.clerk_jwks_url,
            ssl_context=get_ssl_context(),
            cache_keys=True,
            max_cached_keys=32,
            cache_jwk_set=True,
            lifespan=300,
            timeout=5.0,
            cooldown_duration=30,
        )
        _jwks_client_url = settings.clerk_jwks_url
    return _jwks_client


def _is_negative_kid_cached(jwks_url: str, kid: str | None) -> bool:
    key = (jwks_url, kid)
    now = time.monotonic()
    with _negative_kid_lock:
        exp = _negative_kid_cache.get(key)
        if exp is None:
            return False
        if now >= exp:
            _negative_kid_cache.pop(key, None)
            return False
        _negative_kid_cache.move_to_end(key)
        return True


def _record_negative_kid(jwks_url: str, kid: str | None) -> None:
    key = (jwks_url, kid)
    exp = time.monotonic() + _NEGATIVE_KID_TTL_SECONDS
    with _negative_kid_lock:
        _negative_kid_cache[key] = exp
        _negative_kid_cache.move_to_end(key)
        while len(_negative_kid_cache) > _NEGATIVE_KID_CACHE_MAX:
            _negative_kid_cache.popitem(last=False)


def verify_clerk_token(token: str, settings: Settings) -> dict[str, Any]:
    if not clerk_configured(settings):
        raise HTTPException(status_code=401, detail="Clerk is not configured")
    if len(token) > _MAX_BEARER_JWT_CHARS:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    assert settings.clerk_jwks_url
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256":
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        kid = header.get("kid")
        if kid is not None and (not isinstance(kid, str) or not kid or len(kid) > 128):
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        if _is_negative_kid_cached(settings.clerk_jwks_url, kid):
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        client = _get_jwks_client(settings)
        try:
            signing_key = client.get_signing_key_from_jwt(token)
        except jwt.PyJWKClientConnectionError:
            # Never poison the negative-kid cache on transient JWKS fetch/network
            # errors so retries can succeed immediately once the provider recovers.
            raise
        except jwt.PyJWKClientError as exc:
            _record_negative_kid(settings.clerk_jwks_url, kid)
            raise exc
        # Enforce `aud` whenever we can. Clerk session tokens often omit `aud`,
        # so requiring it unconditionally would break logins; disabling it
        # entirely would accept a token minted for a different app on the same
        # issuer. So: if CLERK_AUDIENCE is set, the token must present a
        # matching `aud`; if it is unset, a token that nonetheless carries an
        # `aud` is rejected (we cannot confirm it was minted for this app).
        #
        # Normalize an empty/blank CLERK_AUDIENCE to None: ``CLERK_AUDIENCE=`` in
        # a .env loads as "" (not None), and audience="" would reject every login.
        expected_audience = (settings.clerk_audience or "").strip() or None
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=settings.clerk_issuer,
            audience=expected_audience,
            options={"verify_aud": expected_audience is not None},
            # 60s leeway to tolerate local clock skew/drift against Clerk servers
            leeway=60,
        )
        # Inspect `aud` only after the signature is verified, and treat it as
        # present if any listed audience is non-empty (PyJWT returns a list).
        if expected_audience is None:
            aud = payload.get("aud")
            if isinstance(aud, (list, tuple, set)):
                aud_items = aud
            elif aud is None:
                aud_items = []
            else:
                aud_items = [aud]
            if any(str(a).strip() for a in aud_items):
                raise HTTPException(
                    status_code=401,
                    detail="Token audience not allowed; set CLERK_AUDIENCE",
                )
        return payload
    except jwt.PyJWTError as exc:
        logger.info("clerk_jwt_invalid error=%s", exc)
        raise HTTPException(status_code=401, detail="Invalid or expired token") from exc


def _link_email_user(
    db: Session,
    email: str,
    clerk_user_id: str,
    *,
    require_unlinked: bool = False,
) -> User | None:
    by_email = db.scalar(select(User).where(User.email == email))
    if by_email is None:
        return None
    if by_email.clerk_user_id:
        if not require_unlinked or by_email.clerk_user_id != clerk_user_id:
            raise HTTPException(
                status_code=401,
                detail="This email is already linked to a different account.",
            )
        return by_email
    by_email.clerk_user_id = clerk_user_id
    return by_email


def upsert_clerk_user(db: Session, *, clerk_user_id: str, email: str) -> User:
    user = db.scalar(select(User).where(User.clerk_user_id == clerk_user_id))
    if user is None:
        # Never hijack an email already linked to another Clerk identity.
        by_email = _link_email_user(db, email, clerk_user_id)
        try:
            with db.begin_nested():
                if by_email is not None:
                    user = by_email
                else:
                    user = User(clerk_user_id=clerk_user_id, email=email)
                    db.add(user)
                db.flush()
        except IntegrityError:
            existing = db.scalar(select(User).where(User.clerk_user_id == clerk_user_id))
            if existing is not None:
                return existing
            recovered = _link_email_user(db, email, clerk_user_id, require_unlinked=True)
            if recovered is not None:
                db.flush()
                return recovered
            raise
    elif user.email != email and email and not email.endswith("@users.clerk.local"):
        try:
            with db.begin_nested():
                user.email = email
                db.flush()
        except IntegrityError:
            logger.warning(
                "clerk_email_update_conflict user_id=%s clerk_user_id=%s",
                user.id,
                clerk_user_id,
            )
    return user


def ensure_default_workspace(db: Session, user: User) -> Workspace:
    # Serialize concurrent first-login provisioning for the same user by locking
    # their User row under PostgreSQL READ COMMITTED; otherwise two parallel /me
    # calls can both observe zero memberships and each create a workspace.
    if getattr(db, "get_bind", None) is not None and db.get_bind().dialect.name == "postgresql":
        db.execute(select(User.id).where(User.id == user.id).with_for_update()).first()

    membership = db.scalar(
        select(WorkspaceMember).where(WorkspaceMember.user_id == user.id).limit(1)
    )
    if membership is not None:
        workspace = db.get(Workspace, membership.workspace_id)
        assert workspace is not None
        return workspace

    workspace = Workspace(name=f"{user.email.split('@')[0][:200]}'s workspace")
    db.add(workspace)
    db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"))
    db.flush()
    return workspace


def _touch_api_key_last_used(key_id: uuid.UUID) -> None:
    """Background write: refresh an API key's ``last_used_at`` in its own session.

    Runs via FastAPI BackgroundTasks after the response is sent, so the
    request-scoped session in :func:`get_current_principal` stays read-only.
    Best-effort: a stale timestamp must never fail a request.
    """
    try:
        from datetime import UTC, datetime

        from app.db import SessionLocal
        from app.models import ApiKey

        session = SessionLocal()
    except Exception as exc:  # noqa: BLE001 - never fail the request path
        logger.debug("api_key_touch_setup_failed error=%s", exc)
        return
    try:
        row = session.get(ApiKey, key_id)
        if row is not None:
            row.last_used_at = datetime.now(UTC)
            session.commit()
    except Exception as exc:  # noqa: BLE001 - best-effort timestamp
        session.rollback()
        logger.debug("api_key_touch_failed error=%s", exc)
    finally:
        session.close()


def sync_clerk_principal(db: Session, *, clerk_user_id: str, email: str) -> User:
    """Explicit provisioning path for Clerk users. COMMITS.

    :func:`get_current_principal` is read-only; first-login provisioning is
    deferred to a background task. Endpoints that need the user row
    immediately (e.g. workspace bootstrap) should call this explicitly
    instead of relying on auth side effects.
    """
    user = upsert_clerk_user(db, clerk_user_id=clerk_user_id, email=email)
    ensure_default_workspace(db, user)
    db.commit()
    db.refresh(user)
    return user


def _sync_clerk_user_background(clerk_user_id: str, email: str) -> None:
    """Background provisioning for first-login Clerk users (own session)."""
    try:
        from app.db import SessionLocal

        session = SessionLocal()
    except Exception as exc:  # noqa: BLE001 - never fail the request path
        logger.debug("clerk_sync_setup_failed error=%s", exc)
        return
    try:
        sync_clerk_principal(session, clerk_user_id=clerk_user_id, email=email)
    except Exception as exc:  # noqa: BLE001 - best-effort provisioning
        session.rollback()
        logger.debug("clerk_sync_failed error=%s", exc)
    finally:
        session.close()


def _extract_bearer_token(authorization: str | None) -> tuple[bool, str | None]:
    if not authorization or not authorization.lower().startswith("bearer "):
        return False, None
    return True, authorization.split(" ", 1)[1].strip()


def _principal_from_api_key(
    key: ApiKey,
    ws: Workspace,
    user: User | None,
    *,
    include_user: bool,
) -> AuthPrincipal:
    return AuthPrincipal(
        user=user if include_user else None,
        is_internal=False,
        email=user.email if user else f"apikey@{ws.id}",
        api_key_workspace_id=ws.id,
        role_hint=_api_key_role(key),
        api_key_id=key.id,
        api_key_user_id=user.id if user else None,
    )


def _clerk_identity_from_token(token: str, settings: Settings) -> tuple[str, str]:
    payload = verify_clerk_token(token, settings)
    clerk_user_id = str(payload.get("sub") or "")
    if not clerk_user_id:
        raise HTTPException(status_code=401, detail="Token missing subject")
    email = (
        payload.get("email") or payload.get("primary_email") or f"{clerk_user_id}@users.clerk.local"
    )
    if isinstance(email, list):
        email = email[0] if email else f"{clerk_user_id}@users.clerk.local"
    return clerk_user_id, str(email)


def is_valid_internal_token(x_internal_token: str | None, settings: Settings) -> bool:
    """Constant-time check for ``X-Internal-Token``; refuses empty config secrets."""
    return bool(settings.internal_api_token) and hmac.compare_digest(
        (x_internal_token or "").encode("utf-8"),
        settings.internal_api_token.encode("utf-8"),
    )


def get_current_principal(
    request: Request,
    background_tasks: BackgroundTasks,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthPrincipal:
    """Resolve the caller. READ-ONLY: never commits or flushes ``db``.

    Writes that used to happen here moved out of the request path:
    API-key ``last_used_at`` touches run in :func:`_touch_api_key_last_used`
    via BackgroundTasks, and Clerk user/workspace provisioning runs in
    :func:`_sync_clerk_user_background` (or explicitly via
    :func:`sync_clerk_principal`). The verified principal is stashed on
    ``request.state.auth_principal`` for the rate limiter — which must only
    ever trust this value, never a self-parsed JWT claim.
    """
    cached_principal = getattr(request.state, "auth_principal", None)
    has_bearer, token = _extract_bearer_token(authorization)

    if has_bearer:
        if getattr(request.state, "_bearer_auth_rejected", False):
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
        if not token:
            raise HTTPException(status_code=401, detail="Empty bearer token")

        if token.startswith("mtw_"):
            if (
                cached_principal is not None
                and not cached_principal.is_internal
                and cached_principal.api_key_workspace_id is not None
            ):
                user = cached_principal.user
                if user is None and cached_principal.api_key_user_id is not None:
                    user = db.scalar(
                        select(User).where(User.id == cached_principal.api_key_user_id)
                    )
                if (
                    cached_principal.api_key_id is not None
                    and background_tasks is not None
                    and not getattr(request.state, "_api_key_touched", False)
                ):
                    background_tasks.add_task(_touch_api_key_last_used, cached_principal.api_key_id)
                    request.state._api_key_touched = True
                principal = AuthPrincipal(
                    user=user,
                    is_internal=False,
                    email=cached_principal.email,
                    api_key_workspace_id=cached_principal.api_key_workspace_id,
                    role_hint=cached_principal.role_hint,
                    api_key_id=cached_principal.api_key_id,
                    api_key_user_id=cached_principal.api_key_user_id,
                )
                request.state.auth_principal = principal
                return principal

            from app.services.api_keys import lookup_api_key

            found = lookup_api_key(db, token)
            if found is None:
                raise HTTPException(status_code=401, detail="Invalid API key")
            key_row, ws, user = found
            key_id = key_row.id
            try:
                db.rollback()
            except Exception:  # noqa: BLE001 - rollback is best-effort cleanup
                pass
            if background_tasks is not None and not getattr(
                request.state, "_api_key_touched", False
            ):
                background_tasks.add_task(_touch_api_key_last_used, key_id)
                request.state._api_key_touched = True
            principal = _principal_from_api_key(key_row, ws, user, include_user=True)
            request.state.auth_principal = principal
            return principal

        if (
            cached_principal is not None
            and not cached_principal.is_internal
            and cached_principal.clerk_user_id
        ):
            clerk_user_id = cached_principal.clerk_user_id
            email = cached_principal.email or f"{clerk_user_id}@users.clerk.local"
        else:
            if not clerk_configured(settings):
                raise HTTPException(
                    status_code=401,
                    detail="Bearer auth requires Clerk configuration or an mtw_ API key",
                )
            clerk_user_id, email = _clerk_identity_from_token(token, settings)

        user = db.scalar(select(User).where(User.clerk_user_id == clerk_user_id))
        if user is None:
            if background_tasks is not None:
                background_tasks.add_task(_sync_clerk_user_background, clerk_user_id, email)
            principal = AuthPrincipal(
                user=None, is_internal=False, clerk_user_id=clerk_user_id, email=email
            )
            request.state.auth_principal = principal
            return principal
        if (
            email
            and not email.endswith("@users.clerk.local")
            and user.email != email
            and background_tasks is not None
        ):
            background_tasks.add_task(_sync_clerk_user_background, clerk_user_id, email)
        principal = AuthPrincipal(
            user=user, is_internal=False, clerk_user_id=clerk_user_id, email=user.email
        )
        request.state.auth_principal = principal
        return principal

    if is_valid_internal_token(x_internal_token, settings):
        principal = AuthPrincipal(
            user=None, is_internal=True, email="internal@local", role_hint="owner"
        )
        request.state.auth_principal = principal
        return principal

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing authentication (Bearer token, API key, or X-Internal-Token)",
    )


ROLE_RANK = {"viewer": 1, "member": 2, "admin": 3, "owner": 4}


def _api_key_role(key: ApiKey) -> str:
    """Resolve an API key's workspace role, failing closed.

    Keys minted before roles existed (or with an out-of-range value) fall back
    to the least-privileged role rather than silently escalating to admin.
    "owner" is deliberately not attainable via an API key: ownership is a
    human-workspace concept and keys should not be able to act as owners.
    """
    role = (getattr(key, "role", None) or "").strip().lower()
    if role in ROLE_RANK and role != "owner":
        return role
    return "viewer"


def require_workspace_member(
    workspace_id: uuid.UUID,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> Workspace:
    if principal.is_internal:
        workspace = db.get(Workspace, workspace_id)
        if workspace is None:
            raise HTTPException(status_code=404, detail="Workspace not found")
        principal.role_hint = "owner"
        return workspace

    # API key scoped to one workspace
    if principal.api_key_workspace_id is not None:
        if principal.api_key_workspace_id != workspace_id:
            raise HTTPException(status_code=404, detail="Workspace not found")
        if principal.api_key_user_id is not None:
            row = db.execute(
                select(Workspace, WorkspaceMember.role)
                .join(
                    WorkspaceMember,
                    (WorkspaceMember.workspace_id == Workspace.id)
                    & (WorkspaceMember.user_id == principal.api_key_user_id),
                )
                .where(Workspace.id == workspace_id)
            ).first()
            if row is None:
                raise HTTPException(status_code=404, detail="Workspace not found")
            workspace, member_role = row
            key_role = principal.role_hint or "viewer"
            principal.role_hint = (
                key_role
                if ROLE_RANK.get(key_role, 0) <= ROLE_RANK.get(member_role, 0)
                else member_role
            )
            return workspace
        workspace = db.get(Workspace, workspace_id)
        if workspace is None:
            raise HTTPException(status_code=404, detail="Workspace not found")
        # role_hint already reflects the key's stored role; default to the
        # least-privileged role rather than admin so an unset role fails closed.
        principal.role_hint = principal.role_hint or "viewer"
        return workspace

    if principal.user is None:
        raise HTTPException(status_code=401, detail="Unauthenticated")

    # Fetch Workspace + WorkspaceMember.role in a single round-trip instead of
    # two sequential queries (cuts remote Postgres auth overhead in half).
    row = db.execute(
        select(Workspace, WorkspaceMember.role)
        .join(
            WorkspaceMember,
            (WorkspaceMember.workspace_id == Workspace.id)
            & (WorkspaceMember.user_id == principal.user.id),
        )
        .where(Workspace.id == workspace_id)
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    workspace, role = row
    principal.role_hint = role
    return workspace


def require_human_principal(
    principal: AuthPrincipal = Depends(get_current_principal),
) -> AuthPrincipal:
    """Reject workspace-scoped API keys on non-workspace account mutations."""
    if getattr(principal, "api_key_workspace_id", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="API keys are scoped to a single workspace and cannot perform this action",
        )
    return principal


def require_role(min_role: str):
    """Dependency factory: require membership role >= min_role on workspace path param."""

    def _dep(
        workspace_id: uuid.UUID,
        principal: AuthPrincipal = Depends(get_current_principal),
        db: Session = Depends(get_db),
    ) -> Workspace:
        workspace = require_workspace_member(workspace_id, principal, db)
        role = principal.role_hint or "viewer"
        if ROLE_RANK.get(role, 0) < ROLE_RANK.get(min_role, 99):
            raise HTTPException(status_code=403, detail=f"Requires role {min_role} or higher")
        return workspace

    return _dep


def list_user_workspaces(db: Session, principal: AuthPrincipal) -> list[Workspace]:
    if principal.is_internal:
        return list(db.scalars(select(Workspace).order_by(Workspace.created_at)).all())
    if principal.api_key_workspace_id is not None:
        ws = db.get(Workspace, principal.api_key_workspace_id)
        return [ws] if ws is not None else []
    if principal.user is None:
        return []
    return list(
        db.scalars(
            select(Workspace)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(WorkspaceMember.user_id == principal.user.id)
            .order_by(Workspace.created_at)
        ).all()
    )


def resolve_principal_for_rate_limit(request: Request) -> AuthPrincipal | None:
    """Best-effort verified principal lookup for SlowAPIMiddleware.

    Runs before FastAPI route dependencies so per-principal rate limits key on
    the verified caller rather than falling back to client IP. Never raises on
    missing/invalid credentials; route dependencies remain authoritative.
    """
    settings = get_settings()
    has_bearer, token = _extract_bearer_token(request.headers.get("authorization"))
    if has_bearer:
        if getattr(request.state, "_bearer_auth_rejected", False):
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
        if not token:
            request.state._bearer_auth_rejected = True
            return None
        if token.startswith("mtw_"):
            try:
                from app.db import SessionLocal
                from app.services.api_keys import lookup_api_key

                session = SessionLocal()
            except Exception:  # noqa: BLE001
                return None
            try:
                found = lookup_api_key(session, token)
                if found is None:
                    request.state._bearer_auth_rejected = True
                    return None
                return _principal_from_api_key(*found, include_user=False)
            except Exception:  # noqa: BLE001
                return None
            finally:
                try:
                    session.rollback()
                except Exception:  # noqa: BLE001
                    pass
                session.close()
        if not clerk_configured(settings):
            request.state._bearer_auth_rejected = True
            return None
        try:
            clerk_user_id, email = _clerk_identity_from_token(token, settings)
        except HTTPException:
            request.state._bearer_auth_rejected = True
            return None
        return AuthPrincipal(user=None, is_internal=False, clerk_user_id=clerk_user_id, email=email)

    if is_valid_internal_token(request.headers.get("x-internal-token"), settings):
        return AuthPrincipal(user=None, is_internal=True, email="internal@local", role_hint="owner")
    return None
