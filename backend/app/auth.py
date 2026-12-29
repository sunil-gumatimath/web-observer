"""Authentication and workspace authorization.

Modes:
1. GitHub OAuth session cookie (`wo_session` by default, DB-backed)
2. Workspace-scoped API key (`Authorization: Bearer mtw_...`)
3. Internal token (`X-Internal-Token`) for local/dev and smoke tests
"""

from __future__ import annotations

import hmac
import logging
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, Depends, Header, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.models import ApiKey, User, Workspace, WorkspaceMember
from app.services.sessions import (
    cache_rate_limit_user_id,
    evict_rate_limit_user_id,
    get_cached_rate_limit_user_id,
    lookup_session,
)

logger = logging.getLogger(__name__)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass
class AuthPrincipal:
    """Authenticated caller."""

    user: User | None
    is_internal: bool
    github_user_id: str | None = None
    email: str | None = None
    api_key_workspace_id: uuid.UUID | None = None
    role_hint: str | None = None  # from membership when scoped
    api_key_id: uuid.UUID | None = None
    api_key_user_id: uuid.UUID | None = None
    session_user_id: uuid.UUID | None = None
    auth_method: str | None = None  # "session" | "api_key" | "internal"
    # True when resolved solely from the short-TTL rate-limit cache; authorization
    # dependencies must NEVER trust this flag and always re-verify against the DB.
    rl_only: bool = False

    @property
    def user_id(self) -> uuid.UUID | None:
        if self.user is not None:
            return self.user.id
        return self.session_user_id


def github_oauth_configured(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return settings.github_oauth_configured


def _normalize_origin(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        parts = urlsplit(raw.strip())
    except ValueError:
        # Malformed authority (e.g. an unclosed IPv6 literal) is untrusted input.
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def verify_csrf_origin(request: Request, settings: Settings) -> None:
    """Fail closed on cookie-authenticated mutations from untrusted origins.

    Cookies are attached automatically by browsers, so state-changing endpoints
    must confirm the request originated from an explicitly allowed frontend origin.
    """
    if request.method.upper() in _SAFE_METHODS:
        return
    raw_origin = request.headers.get("origin")
    if raw_origin is not None:
        origin = _normalize_origin(raw_origin)
    else:
        origin = _normalize_origin(request.headers.get("referer"))
    allowed = {
        norm
        for candidate in settings.cors_origin_list
        if (norm := _normalize_origin(candidate)) is not None
    }
    if origin is None or origin not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-origin request rejected",
        )


def _link_email_user(
    db: Session,
    email: str,
    github_user_id: str,
    *,
    require_unlinked: bool = False,
) -> User | None:
    # Case-insensitive: GitHub lowercases emails, stored rows may predate that.
    normalized = email.strip().lower()
    matches = db.scalars(select(User).where(func.lower(User.email) == normalized)).all()
    if not matches:
        return None
    by_email = matches[0]
    if len(matches) > 1:
        # Case variants of one email can be different accounts. Never guess.
        exact = [candidate for candidate in matches if candidate.email == normalized]
        if len(exact) != 1:
            raise HTTPException(
                status_code=409,
                detail="This email matches multiple accounts. An administrator must resolve it.",
            )
        by_email = exact[0]
    if by_email is None:
        return None
    if by_email.github_user_id:
        if not require_unlinked or by_email.github_user_id != github_user_id:
            raise HTTPException(
                status_code=401,
                detail="This email is already linked to a different account.",
            )
        return by_email
    by_email.github_user_id = github_user_id
    return by_email


def upsert_github_user(
    db: Session,
    *,
    github_user_id: str,
    email: str,
    email_verified: bool,
    github_login: str | None = None,
    avatar_url: str | None = None,
) -> User:
    """Create or update a user from a verified GitHub OAuth identity.

    Existing user rows are linked by email *only* when GitHub confirms the
    email address is verified, preventing account takeover via unverified emails.
    """
    normalized_email = email.strip().lower()
    user = db.scalar(select(User).where(User.github_user_id == github_user_id))
    if user is None:
        by_email: User | None = None
        try:
            with db.begin_nested():
                by_email = (
                    _link_email_user(db, normalized_email, github_user_id)
                    if email_verified
                    else None
                )
                if by_email is not None:
                    user = by_email
                    if github_login is not None:
                        user.github_login = github_login
                    if avatar_url is not None:
                        user.avatar_url = avatar_url
                else:
                    user = User(
                        github_user_id=github_user_id,
                        github_login=github_login,
                        avatar_url=avatar_url,
                        email=normalized_email,
                    )
                    db.add(user)
                db.flush()
        except IntegrityError:
            if by_email is not None and hasattr(db, "expire"):
                db.expire(by_email)
            existing = db.scalar(select(User).where(User.github_user_id == github_user_id))
            if existing is not None:
                return existing
            if email_verified:
                recovered = _link_email_user(
                    db, normalized_email, github_user_id, require_unlinked=True
                )
                if recovered is not None:
                    if github_login is not None:
                        recovered.github_login = github_login
                    if avatar_url is not None:
                        recovered.avatar_url = avatar_url
                    db.flush()
                    return recovered
            raise
        return user

    if github_login is not None and user.github_login != github_login:
        user.github_login = github_login
    if avatar_url is not None and user.avatar_url != avatar_url:
        user.avatar_url = avatar_url
    if email_verified and normalized_email and user.email != normalized_email:
        try:
            with db.begin_nested():
                user.email = normalized_email
                db.flush()
        except IntegrityError:
            logger.warning(
                "github_email_update_conflict user_id=%s github_user_id=%s",
                user.id,
                github_user_id,
            )
    return user


def ensure_default_workspace(db: Session, user: User) -> Workspace:
    # Serialize concurrent first-login provisioning for the same user by locking
    # their User row under PostgreSQL READ COMMITTED; otherwise two parallel
    # logins can both observe zero memberships and each create a workspace.
    if getattr(db, "get_bind", None) is not None and db.get_bind().dialect.name == "postgresql":
        db.execute(select(User.id).where(User.id == user.id).with_for_update()).first()

    membership = db.scalar(
        select(WorkspaceMember).where(WorkspaceMember.user_id == user.id).limit(1)
    )
    if membership is not None:
        workspace = db.get(Workspace, membership.workspace_id)
        assert workspace is not None
        return workspace

    label = (user.github_login or user.email.split("@")[0])[:200]
    workspace = Workspace(name=f"{label}'s workspace")
    db.add(workspace)
    db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"))
    db.flush()
    return workspace


def sync_github_principal(
    db: Session,
    *,
    github_user_id: str,
    email: str,
    email_verified: bool,
    github_login: str | None = None,
    avatar_url: str | None = None,
) -> User:
    """Provision or update a GitHub OAuth user and default workspace. COMMITS."""
    user = upsert_github_user(
        db,
        github_user_id=github_user_id,
        email=email,
        email_verified=email_verified,
        github_login=github_login,
        avatar_url=avatar_url,
    )
    ensure_default_workspace(db, user)
    db.commit()
    db.refresh(user)
    return user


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
        auth_method="api_key",
    )


def _principal_from_session_user(user: User, *, include_user: bool) -> AuthPrincipal:
    return AuthPrincipal(
        user=user if include_user else None,
        is_internal=False,
        github_user_id=user.github_user_id,
        email=user.email,
        session_user_id=user.id,
        auth_method="session",
    )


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

    API-key ``last_used_at`` touches run in :func:`_touch_api_key_last_used`
    via BackgroundTasks. The verified principal is stashed on
    ``request.state.auth_principal`` for the rate limiter.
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
                    auth_method="api_key",
                )
                request.state.auth_principal = principal
                return principal

            from app.services.api_keys import lookup_api_key

            found = lookup_api_key(db, token)
            if found is None:
                raise HTTPException(status_code=401, detail="Invalid API key")
            key_row, ws, user = found
            key_id = key_row.id
            principal = _principal_from_api_key(key_row, ws, user, include_user=True)
            if background_tasks is not None and not getattr(
                request.state, "_api_key_touched", False
            ):
                background_tasks.add_task(_touch_api_key_last_used, key_id)
                request.state._api_key_touched = True
            request.state.auth_principal = principal
            return principal

        raise HTTPException(
            status_code=401,
            detail="Bearer auth requires an mtw_ API key; sign in with GitHub for browser sessions",
        )

    session_cookie = request.cookies.get(settings.session_cookie_name)
    if session_cookie:
        if (
            cached_principal is not None
            and not cached_principal.is_internal
            and not getattr(cached_principal, "rl_only", False)
            and cached_principal.auth_method == "session"
            and cached_principal.session_user_id is not None
        ):
            user = cached_principal.user
            if user is None:
                user = db.get(User, cached_principal.session_user_id)
            if user is not None:
                verify_csrf_origin(request, settings)
                principal = _principal_from_session_user(user, include_user=True)
                request.state.auth_principal = principal
                return principal

        found_session = lookup_session(db, session_cookie)
        if found_session is not None:
            _sess, user = found_session
            verify_csrf_origin(request, settings)
            cache_rate_limit_user_id(session_cookie, user.id)
            principal = _principal_from_session_user(user, include_user=True)
            request.state.auth_principal = principal
            return principal
        evict_rate_limit_user_id(session_cookie)

    if is_valid_internal_token(x_internal_token, settings):
        principal = AuthPrincipal(
            user=None,
            is_internal=True,
            email="internal@local",
            role_hint="owner",
            auth_method="internal",
        )
        request.state.auth_principal = principal
        return principal

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing authentication (session cookie, API key, or X-Internal-Token)",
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
        principal.role_hint = principal.role_hint or "viewer"
        return workspace

    if principal.user is None:
        raise HTTPException(status_code=401, detail="Unauthenticated")

    # Fetch Workspace + WorkspaceMember.role in a single round-trip.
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
        if principal.api_key_user_id is not None:
            ws = db.scalar(
                select(Workspace)
                .join(
                    WorkspaceMember,
                    (WorkspaceMember.workspace_id == Workspace.id)
                    & (WorkspaceMember.user_id == principal.api_key_user_id),
                )
                .where(Workspace.id == principal.api_key_workspace_id)
            )
            return [ws] if ws is not None else []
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
            return None
        if not token or not token.startswith("mtw_"):
            request.state._bearer_auth_rejected = True
            return None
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

    session_cookie = request.cookies.get(settings.session_cookie_name)
    if session_cookie:
        cached_uid = get_cached_rate_limit_user_id(session_cookie)
        if cached_uid is not None:
            return AuthPrincipal(
                user=None,
                is_internal=False,
                session_user_id=cached_uid,
                auth_method="session",
                rl_only=True,
            )
        try:
            from app.db import SessionLocal

            session = SessionLocal()
        except Exception:  # noqa: BLE001
            return None
        try:
            found_session = lookup_session(session, session_cookie)
            if found_session is None:
                return None
            _sess, user = found_session
            cache_rate_limit_user_id(session_cookie, user.id)
            return _principal_from_session_user(user, include_user=False)
        except Exception:  # noqa: BLE001
            return None
        finally:
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
            session.close()

    if is_valid_internal_token(request.headers.get("x-internal-token"), settings):
        return AuthPrincipal(
            user=None,
            is_internal=True,
            email="internal@local",
            role_hint="owner",
            auth_method="internal",
        )
    return None
