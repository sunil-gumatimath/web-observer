from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import (
    AuthPrincipal,
    get_current_principal,
    list_user_workspaces,
    require_human_principal,
    require_role,
    require_workspace_member,
)
from app.config import get_settings
from app.db import get_db
from app.models import (
    User,
    Workspace,
    WorkspaceMember,
)
from app.schemas import (
    MeOut,
    WorkspaceCreate,
    WorkspaceOut,
    WorkspaceUpdate,
)
from app.services.audit import write_audit
from app.services.crypto import encrypt_secret

Principal = Annotated[AuthPrincipal, Depends(get_current_principal)]
HumanPrincipal = Annotated[AuthPrincipal, Depends(require_human_principal)]
Db = Annotated[Session, Depends(get_db)]

router = APIRouter(prefix="/api/v1", tags=["workspaces"])


@router.get("/me", response_model=MeOut)
def me(principal: Principal, db: Db) -> MeOut:
    workspaces = list_user_workspaces(db, principal)
    return MeOut(
        id=principal.user_id,
        email=principal.email or (principal.user.email if principal.user else None),
        github_user_id=principal.github_user_id
        or (principal.user.github_user_id if principal.user else None),
        github_login=principal.user.github_login if principal.user else None,
        avatar_url=principal.user.avatar_url if principal.user else None,
        is_internal=principal.is_internal,
        workspaces=[WorkspaceOut.model_validate(w) for w in workspaces],
    )


@router.get("/workspaces", response_model=list[WorkspaceOut])
def list_workspaces(principal: Principal, db: Db) -> list[Workspace]:
    return list_user_workspaces(db, principal)


@router.post("/workspaces", response_model=WorkspaceOut, status_code=status.HTTP_201_CREATED)
def create_workspace(body: WorkspaceCreate, principal: HumanPrincipal, db: Db) -> Workspace:
    if getattr(principal, "api_key_workspace_id", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="API keys are scoped to a single workspace and cannot perform this action",
        )
    if principal.is_internal and principal.user is None:
        # Internal callers may create orphan workspaces (seed/tools)
        workspace = Workspace(name=body.name)
        db.add(workspace)
        db.commit()
        db.refresh(workspace)
        return workspace

    if principal.user is None:
        raise HTTPException(status_code=401, detail="Unauthenticated")

    cap = get_settings().max_workspaces_per_user
    if cap > 0:
        # Serialize concurrent creates for this user, so two requests cannot
        # both pass the count below.
        db.scalar(select(User.id).where(User.id == principal.user.id).with_for_update())
        owned = (
            db.scalar(
                select(func.count())
                .select_from(WorkspaceMember)
                .where(
                    WorkspaceMember.user_id == principal.user.id,
                    WorkspaceMember.role == "owner",
                )
            )
            or 0
        )
        if owned >= cap:
            raise HTTPException(
                status_code=403,
                detail=f"Workspace limit reached ({cap}). Contact an administrator to increase your limit.",
            )

    workspace = Workspace(name=body.name)
    db.add(workspace)
    db.flush()
    db.add(
        WorkspaceMember(
            workspace_id=workspace.id,
            user_id=principal.user.id,
            role="owner",
        )
    )
    db.commit()
    db.refresh(workspace)
    return workspace


@router.get("/workspaces/{workspace_id}", response_model=WorkspaceOut)
def get_workspace(
    workspace_id: UUID,
    workspace: Workspace = Depends(require_workspace_member),
) -> Workspace:
    return workspace


@router.patch("/workspaces/{workspace_id}", response_model=WorkspaceOut)
def update_workspace(
    workspace_id: UUID,
    body: WorkspaceUpdate,
    db: Db,
    principal: Principal,
    workspace: Workspace = Depends(require_role("admin")),
) -> Workspace:
    allowed = {
        "name",
        "digest_cadence",
        "digest_hour_utc",
        "ai_summaries_enabled",
        "llm_api_key",
        "llm_api_base",
        "llm_model",
        "resend_api_key",
        "email_from",
    }
    data = body.model_dump(exclude_unset=True)
    for required_field in ("name", "digest_cadence", "digest_hour_utc", "ai_summaries_enabled"):
        if required_field in data and data[required_field] is None:
            raise HTTPException(
                status_code=422,
                detail=f"{required_field} cannot be null",
            )
    validated_base: str | None = None
    if "llm_api_key" in data and not str(data.get("llm_api_key") or "").strip():
        # Clearing a BYO key atomically clears its provider overrides and falls
        # back to the managed server configuration.
        data["llm_api_base"] = None
        data["llm_model"] = None
    if {"llm_api_key", "llm_api_base", "llm_model"}.intersection(data):
        supplied_key = data.get("llm_api_key") if "llm_api_key" in data else workspace.llm_api_key
        final_base = data.get("llm_api_base", workspace.llm_api_base)
        final_model = data.get("llm_model", workspace.llm_model)
        has_key = bool(supplied_key and str(supplied_key).strip())
        has_override = bool(
            (final_base and str(final_base).strip()) or (final_model and str(final_model).strip())
        )
        if has_override and not has_key:
            raise HTTPException(
                status_code=422,
                detail="A workspace LLM API key is required for custom base/model overrides",
            )
        if has_key and not (final_base and str(final_base).strip()):
            raise HTTPException(
                status_code=422,
                detail="A workspace LLM API base is required with a workspace API key",
            )
        if final_base and str(final_base).strip():
            from app.services.ai_summary import validate_provider_base
            from app.services.model_catalog import provider_for_base

            try:
                validated_base = validate_provider_base(str(final_base), resolve_dns=True)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            current_base = (workspace.llm_api_base or "").rstrip("/")
            if (
                workspace.llm_api_key
                and "llm_api_key" not in data
                and "llm_api_base" in data
                and validated_base.rstrip("/") != current_base
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Re-enter the workspace LLM API key when changing the LLM API base",
                )
            if (
                has_key
                and provider_for_base(validated_base) is None
                and not (final_model and str(final_model).strip())
            ):
                raise HTTPException(
                    status_code=422,
                    detail="A workspace LLM model is required for custom provider bases",
                )

    if {"resend_api_key", "email_from"}.intersection(data):
        clearing_resend_key = (
            "resend_api_key" in data and not str(data.get("resend_api_key") or "").strip()
        )
        explicit_email_from = "email_from" in data and bool(
            str(data.get("email_from") or "").strip()
        )
        if clearing_resend_key and explicit_email_from:
            raise HTTPException(
                status_code=422,
                detail="A workspace Resend API key is required for a custom email_from override",
            )
        if clearing_resend_key:
            # Clearing a BYO Resend key atomically clears its sender override.
            data["email_from"] = None
        supplied_resend_key = (
            data.get("resend_api_key") if "resend_api_key" in data else workspace.resend_api_key
        )
        final_email_from = data.get("email_from", workspace.email_from)
        has_resend_key = bool(supplied_resend_key and str(supplied_resend_key).strip())
        has_email_from = bool(final_email_from and str(final_email_from).strip())
        if has_email_from and not has_resend_key:
            raise HTTPException(
                status_code=422,
                detail="A workspace Resend API key is required for a custom email_from override",
            )

    for key, value in data.items():
        if key not in allowed:
            continue
        # Blank strings clear a stored secret/optional field; encrypt sensitive keys at rest
        if key in ("llm_api_key", "resend_api_key", "llm_api_base", "llm_model", "email_from"):
            is_blank = value is None or (isinstance(value, str) and value.strip() == "")
            if is_blank:
                setattr(workspace, key, None)
            elif key in ("llm_api_key", "resend_api_key"):
                setattr(workspace, key, encrypt_secret(str(value)))
            elif key == "llm_api_base" and validated_base is not None:
                setattr(workspace, key, validated_base)
            else:
                setattr(workspace, key, value)
            continue
        setattr(workspace, key, value)
    changed = sorted(data.keys())
    # write_audit flushes internally so workspace changes and the audit row
    # commit atomically. Never log secret values — only which settings changed.
    write_audit(
        db,
        workspace_id=workspace_id,
        principal=principal,
        action="workspace.updated",
        resource_type="workspace",
        resource_id=str(workspace_id),
        meta={"fields": changed},
    )
    db.commit()
    db.refresh(workspace)
    return workspace


@router.get("/workspaces/{workspace_id}/settings")
def get_workspace_settings(
    workspace_id: UUID,
    db: Db,
    workspace: Workspace = Depends(require_workspace_member),
) -> dict:
    from app.config import get_settings
    from app.services.ai_summary import _effective_llm
    from app.services.crypto import decrypt_secret
    from app.services.model_catalog import provider_for_base

    server = get_settings()
    has_workspace_llm_key = bool(workspace.llm_api_key and str(workspace.llm_api_key).strip())
    llm_key_invalid = bool(has_workspace_llm_key and not decrypt_secret(workspace.llm_api_key))
    effective_workspace_llm = (
        has_workspace_llm_key and not llm_key_invalid and bool(workspace.llm_api_base)
    )
    # Server-level provider config: the base URL decides which provider (and
    # therefore which key and default model) is in play. Only expose public
    # catalog bases when the workspace uses the server key, never a private URL.
    server_llm = _effective_llm(None)
    catalog_provider = provider_for_base(server.llm_api_base)
    visible_server_base = catalog_provider.base if catalog_provider is not None else None
    return {
        "workspace_id": str(workspace.id),
        "ai_summaries_enabled": workspace.ai_summaries_enabled,
        "ai_assistant_available": bool(
            server.ai_summaries_enabled
            and workspace.ai_summaries_enabled
            and not llm_key_invalid
            and (effective_workspace_llm or server_llm["api_key"])
        ),
        # Masked booleans — the actual stored keys are never returned.
        "as_llm_api_key": has_workspace_llm_key,
        "llm_key_invalid": llm_key_invalid,
        "llm_using_workspace_key": effective_workspace_llm,
        "llm_api_base": (
            workspace.llm_api_base
            if has_workspace_llm_key and workspace.llm_api_base
            else visible_server_base
        ),
        "llm_model": (
            workspace.llm_model
            if has_workspace_llm_key and workspace.llm_model
            else server_llm["model"]
        ),
        "as_resend_api_key": bool(workspace.resend_api_key),
        "email_from": workspace.email_from or server.email_from,
    }


@router.get("/model-catalog")
def get_model_catalog() -> dict:
    """The selectable LLM models, grouped by provider.

    Public (no workspace scoping): the catalog is static configuration, not
    user data. The UI uses it to populate the model picker instead of
    hard-coding a list that drifts from the provider.
    """
    from app.services.model_catalog import PROVIDERS

    return {
        "providers": [
            {
                "id": provider.id,
                "label": provider.label,
                "base": provider.base,
                "free": provider.free,
                "models": [
                    {
                        "value": model.value,
                        "label": model.label,
                        "note": model.note,
                        "recommended": model.recommended,
                        "verified_200": model.verified_200,
                        "verified_at": model.verified_at,
                    }
                    for model in provider.models
                ],
            }
            for provider in PROVIDERS
        ],
    }
