"""Public share links, team invite links, and public brand assets.

webdog.ai-parity features:
  * Public read-only share links per monitor (unguessable token, no login).
  * Expiring multi-use team invite links.
  * Brand asset images served to the dashboard and public pages.

Only hashed tokens are stored; the plaintext token is shown once at creation.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.auth import (
    ROLE_RANK,
    AuthPrincipal,
    get_current_principal,
    require_human_principal,
    require_role,
    require_workspace_member,
)
from app.db import get_db
from app.models import (
    ChangeEvent,
    Monitor,
    ShareLink,
    Workspace,
    WorkspaceInvite,
    WorkspaceMember,
)
from app.rate_limit import limiter
from app.schemas import (
    PublicShareAlertOut,
    PublicShareMonitorOut,
    PublicShareOut,
    ShareLinkCreate,
    ShareLinkOut,
    WorkspaceInviteCreate,
    WorkspaceInviteOut,
    WorkspaceInviteRedeemOut,
)
from app.services.audit import write_audit
from app.services.branding import (
    brand_asset_allowed,
    is_screenshot_asset_key,
    sniff_image_type,
    verify_screenshot_signature,
)
from app.services.storage import get_bytes
from app.services.tokens import candidate_hashes, new_token

Principal = Annotated[AuthPrincipal, Depends(get_current_principal)]
HumanPrincipal = Annotated[AuthPrincipal, Depends(require_human_principal)]
Db = Annotated[Session, Depends(get_db)]
MemberWs = Annotated[Workspace, Depends(require_role("member"))]
AnyWs = Annotated[Workspace, Depends(require_workspace_member)]
AdminWs = Annotated[Workspace, Depends(require_role("admin"))]

router = APIRouter(prefix="/api/v1", tags=["sharing"])


# ---------------------------------------------------------------------------
# Public read-only share links
# ---------------------------------------------------------------------------


DEFAULT_SHARE_LINK_EXPIRES_DAYS = 30
MAX_ACTIVE_SHARE_LINKS_PER_MONITOR = 10


@router.post(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/share-links",
    response_model=ShareLinkOut,
    status_code=status.HTTP_201_CREATED,
)
def create_share_link(
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    body: ShareLinkCreate,
    db: Db,
    principal: Principal,
    workspace: AdminWs,
    response: Response,
) -> ShareLinkOut:
    response.headers["Cache-Control"] = "private, no-store"
    monitor = db.scalar(
        select(Monitor)
        .where(Monitor.id == monitor_id, Monitor.workspace_id == workspace_id)
        .with_for_update()
    )
    if monitor is None:
        raise HTTPException(status_code=404, detail="Monitor not found")
    now = datetime.now(UTC)
    active_count = (
        db.scalar(
            select(func.count())
            .select_from(ShareLink)
            .where(
                ShareLink.monitor_id == monitor_id,
                ShareLink.workspace_id == workspace_id,
                ShareLink.enabled.is_(True),
                (ShareLink.expires_at.is_(None)) | (ShareLink.expires_at >= now),
            )
        )
        or 0
    )
    if active_count >= MAX_ACTIVE_SHARE_LINKS_PER_MONITOR:
        raise HTTPException(
            status_code=409,
            detail=f"Maximum {MAX_ACTIVE_SHARE_LINKS_PER_MONITOR} active share links per monitor",
        )
    expires_days = (
        body.expires_days if body.expires_days is not None else DEFAULT_SHARE_LINK_EXPIRES_DAYS
    )
    token, token_hash, prefix = new_token()
    row = ShareLink(
        workspace_id=workspace_id,
        monitor_id=monitor_id,
        token_hash=token_hash,
        token_prefix=prefix,
        created_by_user_id=principal.user_id,
        enabled=True,
        expires_at=now + timedelta(days=expires_days),
        note=body.note,
    )
    db.add(row)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="share_link.created",
        resource_type="monitor",
        resource_id=str(monitor_id),
    )
    db.commit()
    db.refresh(row)
    return ShareLinkOut(
        id=row.id,
        monitor_id=row.monitor_id,
        token=token,
        url=f"/share/{token}",
        enabled=row.enabled,
        expires_at=row.expires_at,
        created_at=row.created_at,
        note=row.note,
    )


@router.get(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/share-links",
    response_model=list[dict],
)
def list_share_links(
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    db: Db,
    _workspace: AnyWs,
) -> list[dict]:
    rows = db.scalars(
        select(ShareLink)
        .where(ShareLink.monitor_id == monitor_id, ShareLink.workspace_id == workspace_id)
        .order_by(ShareLink.created_at.desc())
    ).all()
    return [
        {
            "id": str(r.id),
            "monitor_id": str(r.monitor_id),
            "token_prefix": r.token_prefix,
            "enabled": r.enabled,
            "expires_at": r.expires_at.isoformat() if r.expires_at else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "created_by_user_id": str(r.created_by_user_id) if r.created_by_user_id else None,
            "note": r.note,
        }
        for r in rows
    ]


@router.delete(
    "/workspaces/{workspace_id}/monitors/{monitor_id}/share-links/{link_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def revoke_share_link(
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    link_id: uuid.UUID,
    db: Db,
    principal: Principal,
    _workspace: MemberWs,
) -> None:
    row = db.scalar(
        select(ShareLink).where(
            ShareLink.id == link_id,
            ShareLink.monitor_id == monitor_id,
            ShareLink.workspace_id == workspace_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Share link not found")
    is_admin = ROLE_RANK.get(principal.role_hint or "viewer", 0) >= ROLE_RANK["admin"]
    is_creator = principal.user_id is not None and row.created_by_user_id == principal.user_id
    if not (is_admin or is_creator):
        raise HTTPException(
            status_code=403,
            detail="Requires role admin or link creator to revoke share link",
        )
    del_stmt = sa_delete(ShareLink).where(ShareLink.id == link_id)
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    db.execute(del_stmt)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="share_link.revoked",
        resource_type="monitor",
        resource_id=str(monitor_id),
    )
    db.commit()


def _is_expired(
    expires_at: datetime | None,
    now: datetime,
    *,
    null_is_expired: bool = True,
) -> bool:
    if expires_at is None:
        return null_is_expired
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at < now


@router.get("/public/share/{token}", response_model=PublicShareOut)
@limiter.limit("30/minute")
def get_public_share(request: Request, token: str, response: Response, db: Db) -> PublicShareOut:
    response.headers["Cache-Control"] = "private, no-store"
    # Dual-verify: match new HMAC-scheme rows and legacy unsalted rows so
    # old links keep working; new links are issued with the HMAC scheme only.
    row = db.scalar(select(ShareLink).where(ShareLink.token_hash.in_(candidate_hashes(token))))
    now = datetime.now(UTC)
    if row is None or not row.enabled or _is_expired(row.expires_at, now):
        raise HTTPException(status_code=404, detail="Share link not found")

    monitor = db.get(Monitor, row.monitor_id)
    if monitor is None:
        raise HTTPException(status_code=404, detail="Monitor not found")

    events = db.scalars(
        select(ChangeEvent)
        .where(
            ChangeEvent.monitor_id == monitor.id,
            ChangeEvent.workspace_id == row.workspace_id,
            # Public links share signals, not internally held AI-triaged noise.
            ChangeEvent.is_noise.is_(False),
        )
        .order_by(ChangeEvent.created_at.desc())
        .limit(50)
    ).all()

    alerts = [PublicShareAlertOut.model_validate(ev) for ev in events]

    return PublicShareOut(
        monitor=PublicShareMonitorOut(
            monitor_id=monitor.id,
            name=monitor.name,
            url=monitor.url,
            mode=monitor.mode,
            watch_note=monitor.watch_note,
            brand=monitor.brand,
        ),
        alerts=alerts,
        total=len(alerts),
    )


# ---------------------------------------------------------------------------
# Team invite links
# ---------------------------------------------------------------------------


@router.post(
    "/workspaces/{workspace_id}/invites",
    response_model=WorkspaceInviteOut,
    status_code=status.HTTP_201_CREATED,
)
def create_invite(
    workspace_id: uuid.UUID,
    body: WorkspaceInviteCreate,
    db: Db,
    principal: HumanPrincipal,
    workspace: AdminWs,
    response: Response,
) -> WorkspaceInviteOut:
    response.headers["Cache-Control"] = "private, no-store"
    # Owners are never grantable via an admin-minted invite: an admin could
    # create an owner invite and redeem it themselves (self-promotion),
    # bypassing the owner-only member-management endpoints. Role *transfers* to
    # owner stay exclusive to `PATCH /members/{user_id}` (owner-only).
    if body.role not in ("admin", "member", "viewer"):
        raise HTTPException(
            status_code=400,
            detail="Invalid role: invites may grant admin, member, or viewer",
        )
    from app.services.plans import assert_can_add_member
    from app.services.usage import QuotaExceeded

    try:
        assert_can_add_member(db, workspace)
    except QuotaExceeded as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    token, token_hash, prefix = new_token()
    if body.expires_days is None:
        raise HTTPException(status_code=422, detail="expires_days is required for invites")
    row = WorkspaceInvite(
        workspace_id=workspace_id,
        token_hash=token_hash,
        token_prefix=prefix,
        created_by_user_id=principal.user_id,
        role=body.role,
        max_uses=body.max_uses,
        expires_at=datetime.now(UTC) + timedelta(days=body.expires_days),
    )
    db.add(row)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="invite.created",
        resource_type="workspace",
        resource_id=str(workspace_id),
        meta={"role": body.role},
    )
    db.commit()
    db.refresh(row)
    return WorkspaceInviteOut(
        id=row.id,
        token=token,
        url=f"/invite/{token}",
        role=row.role,
        max_uses=row.max_uses,
        use_count=row.use_count,
        expires_at=row.expires_at,
        created_at=row.created_at,
    )


@router.get("/workspaces/{workspace_id}/invites", response_model=list[dict])
def list_invites(
    workspace_id: uuid.UUID,
    db: Db,
    _workspace: AdminWs,
) -> list[dict]:
    rows = db.scalars(
        select(WorkspaceInvite)
        .where(WorkspaceInvite.workspace_id == workspace_id)
        .order_by(WorkspaceInvite.created_at.desc())
    ).all()
    return [
        {
            "id": str(r.id),
            "token_prefix": r.token_prefix,
            "role": r.role,
            "max_uses": r.max_uses,
            "use_count": r.use_count,
            "expires_at": r.expires_at.isoformat() if r.expires_at else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.delete(
    "/workspaces/{workspace_id}/invites/{invite_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def revoke_invite(
    workspace_id: uuid.UUID,
    invite_id: uuid.UUID,
    db: Db,
    principal: Principal,
    _workspace: AdminWs,
) -> None:
    row = db.scalar(
        select(WorkspaceInvite).where(
            WorkspaceInvite.id == invite_id, WorkspaceInvite.workspace_id == workspace_id
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Invite not found")
    del_stmt = sa_delete(WorkspaceInvite).where(WorkspaceInvite.id == invite_id)
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    db.execute(del_stmt)
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="invite.revoked",
        resource_type="workspace",
        resource_id=str(workspace_id),
    )
    db.commit()


@router.get("/invites/{token}/preview")
@limiter.limit("30/minute")
def preview_invite(request: Request, token: str, response: Response, db: Db) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    row = db.scalar(
        select(WorkspaceInvite).where(WorkspaceInvite.token_hash.in_(candidate_hashes(token)))
    )
    now = datetime.now(UTC)
    if row is None or _is_expired(row.expires_at, now):
        raise HTTPException(status_code=404, detail="Invite link not found")
    if row.use_count >= row.max_uses:
        raise HTTPException(status_code=410, detail="Invite link has expired")
    workspace = db.get(Workspace, row.workspace_id)
    return {
        "invite_id": str(row.id),
        "workspace_id": str(row.workspace_id),
        "workspace_name": workspace.name if workspace else "a team workspace",
        "role": row.role,
    }


def _redeem_result(
    db: Session, workspace_id: uuid.UUID, role: str, workspace: Workspace | None = None
) -> WorkspaceInviteRedeemOut:
    ws = workspace or db.get(Workspace, workspace_id)
    return WorkspaceInviteRedeemOut(
        workspace_id=workspace_id,
        workspace_name=ws.name if ws else "the workspace",
        role=role,
        message="You've joined the workspace.",
    )


@router.post("/invites/{token}/redeem", response_model=WorkspaceInviteRedeemOut)
@limiter.limit("10/minute")
def redeem_invite(
    request: Request,
    token: str,
    db: Db,
    principal: AuthPrincipal = Depends(require_human_principal),
) -> WorkspaceInviteRedeemOut:
    if getattr(principal, "api_key_workspace_id", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="API keys are scoped to a single workspace and cannot redeem invites",
        )
    if principal.user is None:
        raise HTTPException(status_code=401, detail="Sign in to accept this invite")

    now = datetime.now(UTC)
    row = db.scalar(
        select(WorkspaceInvite).where(WorkspaceInvite.token_hash.in_(candidate_hashes(token)))
    )
    if row is None or _is_expired(row.expires_at, now):
        raise HTTPException(status_code=404, detail="Invite link not found")
    if row.role == "owner":
        # Defense-in-depth: legacy owner-role invites (pre-fix) are inert at
        # redemption time even if one is still outstanding in the database.
        raise HTTPException(status_code=410, detail="Invite link is no longer valid")

    existing = db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == row.workspace_id,
            WorkspaceMember.user_id == principal.user.id,
        )
    )
    if existing is not None:
        return _redeem_result(db, row.workspace_id, existing.role)

    # Claim a use atomically so concurrent redeems cannot overshoot max_uses.
    # The conditional UPDATE re-evaluates `use_count < max_uses` against the
    # latest committed row version, so the count can never exceed the cap.
    claim_stmt = (
        sa_update(WorkspaceInvite)
        .where(
            WorkspaceInvite.token_hash.in_(candidate_hashes(token)),
            WorkspaceInvite.expires_at.is_not(None),
            WorkspaceInvite.expires_at >= now,
            WorkspaceInvite.use_count < WorkspaceInvite.max_uses,
        )
        .values(use_count=WorkspaceInvite.use_count + 1)
    )
    # pi-lens-ignore: python-sql-injection - ORM Core stmt, params bound
    claimed = db.execute(claim_stmt)
    # rowcount exists on CursorResult; the Result stub omits it.
    if claimed.rowcount != 1:  # type: ignore[attr-defined]
        db.rollback()
        raise HTTPException(status_code=410, detail="Invite link has expired")

    # A concurrent redeem by this user can commit a membership while this
    # request waits on the invite row lock. Check again after the claim.
    existing = db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == row.workspace_id,
            WorkspaceMember.user_id == principal.user.id,
        )
    )
    if existing is not None:
        db.rollback()
        return _redeem_result(db, row.workspace_id, existing.role)

    # Lock the workspace row so concurrent redemptions serialize the seat count.
    workspace = db.scalar(
        select(Workspace).where(Workspace.id == row.workspace_id).with_for_update()
    )
    if workspace is not None:
        from app.services.plans import assert_can_add_member
        from app.services.usage import QuotaExceeded

        try:
            assert_can_add_member(db, workspace)
        except QuotaExceeded as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    db.add(
        WorkspaceMember(
            workspace_id=row.workspace_id,
            user_id=principal.user.id,
            role=row.role,
        )
    )
    write_audit(
        db,
        workspace_id=row.workspace_id,
        principal=principal,
        action="invite.redeemed",
        resource_type="workspace",
        resource_id=str(row.workspace_id),
        meta={"role": row.role},
    )
    db.commit()
    return _redeem_result(db, row.workspace_id, row.role, workspace=workspace)


# ---------------------------------------------------------------------------
# Public brand assets (served to the dashboard and public share pages)
# ---------------------------------------------------------------------------


def _share_token_allows_screenshot(
    db: object,
    object_key: str,
    share_token: str | None,
) -> bool:
    if not share_token or not is_screenshot_asset_key(object_key):
        return False
    scalar_fn = getattr(db, "scalar", None)
    if not callable(scalar_fn):
        return False
    parts = object_key.split("/")
    if len(parts) != 3:
        return False
    try:
        monitor_id = uuid.UUID(parts[1])
    except ValueError:
        return False
    row = scalar_fn(
        select(ShareLink).where(ShareLink.token_hash.in_(candidate_hashes(share_token)))
    )
    if row is None or not getattr(row, "enabled", False):
        return False
    if _is_expired(getattr(row, "expires_at", None), datetime.now(UTC)):
        return False
    if getattr(row, "monitor_id", None) != monitor_id:
        return False
    # Never expose .diff.png or noise/unrelated run screenshots via a share token.
    if object_key.endswith(".diff.png"):
        return False
    if parts[2].endswith(".png"):
        run_stem = parts[2][:-4]
        try:
            run_id = uuid.UUID(run_stem)
        except ValueError:
            return False
        workspace_id = getattr(row, "workspace_id", None)
        if workspace_id is None:
            return False
        from app.models import ChangeEvent

        has_public_event = scalar_fn(
            select(ChangeEvent.id).where(
                ChangeEvent.workspace_id == workspace_id,
                ChangeEvent.monitor_id == monitor_id,
                ChangeEvent.run_id == run_id,
                ChangeEvent.is_noise.is_(False),
            )
        )
        return has_public_event is not None
    return False


def _session_allows_brand_preview(request: Request, db, object_key: str) -> bool:
    from app.services.branding import is_brand_preview_asset_key

    if not is_brand_preview_asset_key(object_key):
        return False
    parts = object_key.split("/")
    try:
        monitor_id = uuid.UUID(parts[1])
    except ValueError:
        return False
    try:
        from app.auth import require_workspace_member
        from app.config import get_settings
        from app.services.sessions import lookup_session

        # Resolve the opaque session cookie directly instead of calling the
        # ``get_current_principal`` dependency: its ``background_tasks`` /
        # header / ``db`` / ``settings`` parameters are FastAPI markers, so a
        # direct call with positional arguments raised AttributeError and every
        # session-authorized preview silently 403'd.
        raw_session = request.cookies.get(get_settings().session_cookie_name)
        if not raw_session:
            return False
        found = lookup_session(db, raw_session)
        if found is None:
            return False
        _session_row, user = found
        monitor = db.get(Monitor, monitor_id)
        if monitor is None:
            return False
        principal = AuthPrincipal(
            user=user,
            is_internal=False,
            session_user_id=user.id,
            auth_method="session",
        )
        require_workspace_member(monitor.workspace_id, principal, db)
        return True
    except HTTPException:
        return False
    except Exception:  # noqa: BLE001
        return False


def _share_token_allows_brand_preview(db, object_key: str, share_token: str) -> bool:
    from app.services.branding import is_brand_preview_asset_key

    scalar_fn = getattr(db, "scalar", None)
    if scalar_fn is None:
        return False
    if not is_brand_preview_asset_key(object_key):
        return False
    parts = object_key.split("/")
    try:
        monitor_id = uuid.UUID(parts[1])
    except ValueError:
        return False
    row = scalar_fn(
        select(ShareLink).where(ShareLink.token_hash.in_(candidate_hashes(share_token)))
    )
    if row is None or not getattr(row, "enabled", False):
        return False
    if _is_expired(getattr(row, "expires_at", None), datetime.now(UTC)):
        return False
    return getattr(row, "monitor_id", None) == monitor_id


_BRAND_ASSET_CACHE_MAX_ITEMS = 128
_BRAND_ASSET_CACHE_MAX_BYTES = 2 * 1024 * 1024
_BRAND_ASSET_CACHE_TTL_SECONDS = 300.0
_brand_asset_cache: OrderedDict[tuple[str, str], tuple[float, bytes, str, str]] = OrderedDict()
_brand_asset_cache_lock = threading.Lock()


def _brand_asset_cache_enabled() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    from app.config import get_settings

    return get_settings().app_env.strip().lower() not in ("test", "testing")


def _get_cached_brand_asset(object_key: str, version: str) -> tuple[bytes, str, str] | None:
    if not _brand_asset_cache_enabled():
        return None
    cache_key = (object_key, version)
    now = time.monotonic()
    with _brand_asset_cache_lock:
        entry = _brand_asset_cache.get(cache_key)
        if entry is None:
            return None
        expires_at, data, media_type, etag = entry
        if expires_at <= now:
            _brand_asset_cache.pop(cache_key, None)
            return None
        _brand_asset_cache.move_to_end(cache_key)
        return data, media_type, etag


def _put_cached_brand_asset(
    object_key: str, version: str, data: bytes, media_type: str, etag: str
) -> None:
    if not _brand_asset_cache_enabled() or len(data) > _BRAND_ASSET_CACHE_MAX_BYTES:
        return
    cache_key = (object_key, version)
    expires_at = time.monotonic() + _BRAND_ASSET_CACHE_TTL_SECONDS
    with _brand_asset_cache_lock:
        _brand_asset_cache[cache_key] = (expires_at, data, media_type, etag)
        _brand_asset_cache.move_to_end(cache_key)
        while len(_brand_asset_cache) > _BRAND_ASSET_CACHE_MAX_ITEMS:
            _brand_asset_cache.popitem(last=False)


@router.get("/public/assets/{object_key:path}")
@limiter.limit("600/minute")
def get_public_brand_asset(
    request: Request,
    object_key: str,
) -> Response:
    from app.services.branding import is_brand_preview_asset_key

    is_brand = brand_asset_allowed(object_key)
    is_brand_preview = is_brand_preview_asset_key(object_key)
    is_screenshot = is_screenshot_asset_key(object_key)
    if not is_brand and not is_screenshot:
        return Response(status_code=404)

    if is_screenshot or is_brand_preview:
        exp = request.query_params.get("exp")
        sig = request.query_params.get("sig")
        share_token = request.query_params.get("share_token")
        authorized = verify_screenshot_signature(object_key, exp=exp, sig=sig)
        if not authorized and (share_token or is_brand_preview):
            dep = request.app.dependency_overrides.get(get_db, get_db)
            gen = dep()
            db = next(gen)
            try:
                if is_brand_preview:
                    if share_token:
                        authorized = _share_token_allows_brand_preview(db, object_key, share_token)
                    if not authorized:
                        authorized = _session_allows_brand_preview(request, db, object_key)
                else:
                    authorized = _share_token_allows_screenshot(db, object_key, share_token or "")
            finally:
                try:
                    next(gen)
                except StopIteration:
                    pass
        if not authorized:
            return Response(status_code=403)

    # Do not let attacker-supplied arbitrary ?v= query strings multiply cache keys.
    version = ""
    is_public_brand = is_brand and not is_brand_preview
    cached = _get_cached_brand_asset(object_key, version) if is_public_brand else None
    if cached is not None:
        data, media_type, etag = cached
    else:
        data = get_bytes(object_key)
        if not data:
            return Response(status_code=404)
        # Serve the type the bytes actually are. Assets were previously always
        # labelled image/png, so SVG/ICO logos (Hacker News ships an SVG favicon)
        # returned 200 but rendered as a broken image in the browser.
        _ext, media_type = sniff_image_type(data)
        etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
        if is_public_brand:
            _put_cached_brand_asset(object_key, version, data, media_type, etag)

    # Brand assets come from arbitrary third-party pages. An SVG is an active
    # document when navigated directly, so serve every asset as a download and
    # under a locked-down CSP: a script smuggled into a re-hosted SVG cannot
    # execute in the application origin. Browsers ignore Content-Disposition
    # for <img src>, so dashboard/share-page rendering is unaffected.
    cache_control = (
        "private, no-store" if (is_screenshot or is_brand_preview) else "public, max-age=86400"
    )
    headers = {
        "Cache-Control": cache_control,
        "Content-Disposition": "attachment",
        "Content-Security-Policy": "sandbox; default-src 'none'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff",
    }
    if is_public_brand:
        headers["ETag"] = etag
        if_none_match = request.headers.get("if-none-match")
        if if_none_match:
            tokens = [tok.strip().removeprefix("W/").strip() for tok in if_none_match.split(",")]
            if "*" in tokens or etag in tokens:
                return Response(status_code=304, headers=headers)

    return Response(
        content=data,
        media_type=media_type,
        headers=headers,
    )
