from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import EmailStr
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.auth import ROLE_RANK, is_valid_internal_token
from app.config import get_settings
from app.db import get_db
from app.models import (
    ApiKey,
    User,
    UserSession,
    Workspace,
    WorkspaceMember,
)
from app.schemas import SeedResponse
from app.services.audit import write_audit
from app.services.retention import purge_expired_snapshots
from app.services.sessions import evict_rate_limit_entries_for_user

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["internal"])


def require_internal_token(x_internal_token: str | None = Header(default=None)) -> None:
    if not is_valid_internal_token(x_internal_token, get_settings()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid internal token"
        )


@router.post(
    "/internal/seed", response_model=SeedResponse, dependencies=[Depends(require_internal_token)]
)
def seed_dev_workspace(
    email: EmailStr = "dev@example.com",  # type: ignore[assignment]
    workspace_name: str = Query(default="Dev Workspace", max_length=255),
    db: Session = Depends(get_db),
) -> SeedResponse:
    settings = get_settings()
    if not settings.is_development and settings.app_env not in ("test", "testing"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email)
        db.add(user)
        db.flush()

    membership = db.scalar(
        select(WorkspaceMember).where(WorkspaceMember.user_id == user.id).limit(1)
    )
    if membership is None:
        workspace = Workspace(name=workspace_name)
        db.add(workspace)
        db.flush()
        db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"))
        db.commit()
        workspace_id = workspace.id
    else:
        workspace_id = membership.workspace_id
        db.commit()

    return SeedResponse(user_id=user.id, workspace_id=workspace_id, email=user.email)


@router.post(
    "/internal/users/relink",
    dependencies=[Depends(require_internal_token)],
)
def relink_user(from_user_id: UUID, to_user_id: UUID, db: Session = Depends(get_db)) -> dict:
    """Move a stranded user's workspace memberships to their current account.

    Recovery path for accounts created before GitHub OAuth linking (#179):
    when the old email can no longer be matched, an operator moves the
    memberships by hand. The source row is kept (other tables reference it);
    only its sessions are revoked.
    """
    if from_user_id == to_user_id:
        return {"moved_memberships": 0, "merged_memberships": 0, "reassigned_api_keys": 0}
    source = db.get(User, from_user_id)
    target = db.get(User, to_user_id)
    if source is None or target is None:
        raise HTTPException(status_code=404, detail="User not found")

    moved = merged = 0
    affected_workspace_ids: list[UUID] = []
    for membership in db.scalars(
        select(WorkspaceMember).where(WorkspaceMember.user_id == source.id)
    ).all():
        affected_workspace_ids.append(membership.workspace_id)
        existing = db.scalar(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == membership.workspace_id,
                WorkspaceMember.user_id == target.id,
            )
        )
        if existing is None:
            membership.user_id = target.id
            moved += 1
            continue
        if ROLE_RANK.get(membership.role, 0) > ROLE_RANK.get(existing.role, 0):
            existing.role = membership.role
        db.delete(membership)
        merged += 1

    reassigned_keys = 0
    if affected_workspace_ids:
        # Only reassign active keys in workspaces whose membership actually moved/merged,
        # so keys from workspaces the source user had already left are not resurrected.
        res = db.execute(
            update(ApiKey)
            .where(
                ApiKey.created_by_user_id == source.id,
                ApiKey.revoked_at.is_(None),
                ApiKey.workspace_id.in_(affected_workspace_ids),
            )
            .values(created_by_user_id=target.id)
        )
        reassigned_keys = res.rowcount or 0  # type: ignore[attr-defined]
    db.execute(delete(UserSession).where(UserSession.user_id == source.id))
    for ws_id in affected_workspace_ids:
        write_audit(
            db,
            workspace_id=ws_id,
            principal=None,
            action="user.relinked",
            resource_type="user",
            resource_id=str(target.id),
            meta={
                "from_user_id": str(source.id),
                "to_user_id": str(target.id),
                "moved_memberships": moved,
                "merged_memberships": merged,
                "reassigned_api_keys": reassigned_keys,
            },
        )
    db.commit()
    evict_rate_limit_entries_for_user(source.id)
    return {
        "moved_memberships": moved,
        "merged_memberships": merged,
        "reassigned_api_keys": reassigned_keys,
    }


@router.post(
    "/internal/retention/purge",
    dependencies=[Depends(require_internal_token)],
)
def internal_retention_purge(
    workspace_id: UUID | None = None,
    db: Session = Depends(get_db),
) -> dict:
    result = purge_expired_snapshots(db, workspace_id=workspace_id)
    logger.info(
        "internal_retention_purge workspace_id=%s snapshots_deleted=%d runs_deleted=%d objects_deleted=%d events_deleted=%d",
        workspace_id,
        result.snapshots_deleted,
        result.runs_deleted,
        result.objects_deleted,
        result.events_deleted,
    )
    return {
        "snapshots_deleted": result.snapshots_deleted,
        "runs_deleted": result.runs_deleted,
        "objects_deleted": result.objects_deleted,
        "events_deleted": result.events_deleted,
    }
