"""Regressions for the auth/main review issues (#180-#186).

Each test pins one finding: malformed Origin handling, channel masking,
OAuth clients ignoring env proxies, and legacy invites without an expiry.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth import _normalize_origin, verify_csrf_origin
from app.config import Settings
from app.routers import auth as auth_router
from app.routers.notifications import _mask_channel_address
from app.routers.sharing import redeem_invite
from tests.helpers import make_request


def _settings(**overrides) -> Settings:
    base = {
        "app_env": "development",
        "secret_key": "s" * 40,
        "internal_api_token": "test-internal-token",
        "frontend_url": "http://localhost:3000",
        "cors_origins": "http://localhost:3000",
    }
    base.update(overrides)
    return Settings(**base)


# #186: malformed IPv6 Origin -> 403, not an unhandled 500
def test_malformed_origin_is_rejected_with_403() -> None:
    assert _normalize_origin("http://[::1") is None
    request = make_request(headers=[(b"origin", b"http://[::1")])
    with pytest.raises(HTTPException) as exc:
        verify_csrf_origin(request, _settings())
    assert exc.value.status_code == 403


# #186: unknown channel types are masked by default, never echoed raw
def test_unknown_channel_type_is_masked() -> None:
    assert _mask_channel_address("pagerduty", "https://secret.example/abc") == "••••"


# #186: OAuth HTTP clients must ignore proxy env vars (they carry the client secret)
def test_oauth_http_clients_ignore_env_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def post(self, *args, **kwargs):
            raise RuntimeError("stop after construction")

    monkeypatch.setattr(auth_router.httpx, "Client", _FakeClient)
    with pytest.raises(RuntimeError):
        auth_router._exchange_github_code(
            settings=_settings(github_client_id="id", github_client_secret="secret"),
            code="code",
            code_verifier="verifier",
        )
    assert captured.get("trust_env") is False


# #186: legacy invites with NULL expiry are dead, not eternal
def test_invite_without_expiry_cannot_be_redeemed() -> None:
    ws_id = uuid.uuid4()
    uid = uuid.uuid4()
    invite = SimpleNamespace(
        workspace_id=ws_id,
        role="member",
        expires_at=None,
        use_count=0,
        max_uses=1,
    )

    class _DB:
        def scalar(self, stmt):
            return invite if "workspace_invites" in str(stmt) else None

        def get(self, model, pk):
            return SimpleNamespace(id=ws_id, name="Team")

    principal = SimpleNamespace(user=SimpleNamespace(id=uid))
    with pytest.raises(HTTPException) as exc:
        redeem_invite(make_request(), "tok", _DB(), principal)
    assert exc.value.status_code == 404


# #179: an ambiguous case-insensitive email match must not guess an account
def test_email_linking_refuses_ambiguous_case_matches() -> None:
    from app.auth import upsert_github_user
    from app.models import User
    from tests.helpers import sqlite_session_factory

    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            db.add_all([User(email="Bob@Example.com"), User(email="BOB@example.com")])
            db.commit()

            with pytest.raises(HTTPException) as exc:
                upsert_github_user(
                    db,
                    github_user_id="gh_ambiguous",
                    email="bob@example.com",
                    email_verified=True,
                    github_login="bob",
                )
            assert exc.value.status_code == 409
    finally:
        engine.dispose()


# #179: migration 033 lowercases only rows that cannot collide
def _migration_033_sql() -> str:
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "033_normalize_user_emails.py"
    )
    spec = importlib.util.spec_from_file_location("migration_033", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.NORMALIZE_EMAILS_SQL


def test_migration_033_lowercases_only_non_conflicting_emails() -> None:
    from sqlalchemy import create_engine, text

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT UNIQUE)"))
            conn.execute(
                text(
                    "INSERT INTO users (id, email) VALUES "
                    "('1', 'Mixed@Example.com'), ('2', 'Dup@Example.com'), ('3', 'dup@example.com')"
                )
            )
            conn.execute(text(_migration_033_sql()))
            rows = dict(conn.execute(text("SELECT id, email FROM users")).all())
        assert rows == {
            "1": "mixed@example.com",
            "2": "Dup@Example.com",
            "3": "dup@example.com",
        }
    finally:
        engine.dispose()


# #181 / #182: production must fail at startup, not at login time
def _prod_env(monkeypatch: pytest.MonkeyPatch, **extra) -> None:
    from app.config import get_settings

    monkeypatch.setitem(Settings.model_config, "env_file", None)
    env = {
        "APP_ENV": "production",
        "SECRET_KEY": "s" * 40,
        "INTERNAL_API_TOKEN": "t" * 40,
        "FRONTEND_URL": "https://app.example.com",
        "GITHUB_CLIENT_ID": "gh-id",
        "GITHUB_CLIENT_SECRET": "gh-secret",
    }
    env.update(extra)
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def test_production_requires_github_oauth(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    _prod_env(monkeypatch, GITHUB_CLIENT_ID=None, GITHUB_CLIENT_SECRET=None)
    try:
        with pytest.raises(RuntimeError, match="GITHUB_CLIENT_ID"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_production_requires_https_frontend_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    _prod_env(monkeypatch, FRONTEND_URL="http://app.example.com")
    try:
        with pytest.raises(RuntimeError, match="https"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_production_rejects_insecure_session_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    _prod_env(monkeypatch, SESSION_COOKIE_SECURE="false")
    try:
        with pytest.raises(RuntimeError, match="SESSION_COOKIE_SECURE"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_split_origin_redirect_uri_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    _prod_env(
        monkeypatch,
        GITHUB_REDIRECT_URI="https://api.example.com/api/v1/auth/github/callback",
    )
    try:
        with pytest.raises(RuntimeError, match="same-origin"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_malformed_frontend_url_fails_with_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    _prod_env(monkeypatch, FRONTEND_URL="https://[::1")
    try:
        with pytest.raises(RuntimeError, match="FRONTEND_URL"):
            get_settings()
    finally:
        get_settings.cache_clear()


# #179: a GitHub email differing only by case must still link the existing user
def test_email_linking_is_case_insensitive() -> None:
    from app.auth import upsert_github_user
    from app.models import User
    from tests.helpers import sqlite_session_factory

    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            existing = User(email="Owner@Example.com")
            db.add(existing)
            db.commit()

            linked = upsert_github_user(
                db,
                github_user_id="gh_case",
                email="owner@example.com",
                email_verified=True,
                github_login="owner",
            )
            assert linked.id == existing.id
            assert linked.github_user_id == "gh_case"
    finally:
        engine.dispose()


# #179: an admin can move a stranded user's workspaces onto their new account
def test_relink_user_moves_memberships_and_keeps_higher_role() -> None:
    from sqlalchemy import select

    from app.models import User, Workspace, WorkspaceMember
    from app.routers.internal import relink_user
    from tests.helpers import sqlite_session_factory

    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            old = User(email="old@example.com")
            new = User(email="new@example.com", github_user_id="gh_new")
            ws_a = Workspace(name="A")
            ws_b = Workspace(name="B")
            db.add_all([old, new, ws_a, ws_b])
            db.flush()
            db.add_all(
                [
                    WorkspaceMember(workspace_id=ws_a.id, user_id=old.id, role="owner"),
                    WorkspaceMember(workspace_id=ws_b.id, user_id=old.id, role="member"),
                    WorkspaceMember(workspace_id=ws_b.id, user_id=new.id, role="admin"),
                ]
            )
            db.commit()

            result = relink_user(from_user_id=old.id, to_user_id=new.id, db=db)
            assert result["moved_memberships"] == 1

            roles = {
                m.workspace_id: m.role
                for m in db.scalars(
                    select(WorkspaceMember).where(WorkspaceMember.user_id == new.id)
                ).all()
            }
            assert roles == {ws_a.id: "owner", ws_b.id: "admin"}
            assert (
                db.scalars(select(WorkspaceMember).where(WorkspaceMember.user_id == old.id)).all()
                == []
            )
    finally:
        engine.dispose()


# #183: per-workspace quotas are multiplied by unlimited workspace creation
def test_workspace_creation_is_capped_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.auth import AuthPrincipal
    from app.models import User
    from app.routers import workspaces as workspaces_router
    from app.schemas import WorkspaceCreate
    from tests.helpers import sqlite_session_factory

    monkeypatch.setattr(
        workspaces_router, "get_settings", lambda: SimpleNamespace(max_workspaces_per_user=2)
    )
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            user = User(email="cap@example.com")
            db.add(user)
            db.commit()
            principal = AuthPrincipal(user=user, is_internal=False, email=user.email)

            workspaces_router.create_workspace(WorkspaceCreate(name="one"), principal, db)
            workspaces_router.create_workspace(WorkspaceCreate(name="two"), principal, db)
            with pytest.raises(HTTPException) as exc:
                workspaces_router.create_workspace(WorkspaceCreate(name="three"), principal, db)
            assert exc.value.status_code == 403
    finally:
        engine.dispose()


# #182: origin comparison for GITHUB_REDIRECT_URI must be case-insensitive
def test_redirect_uri_origin_check_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    _prod_env(
        monkeypatch,
        FRONTEND_URL="https://App.Example.com",
        GITHUB_REDIRECT_URI="HTTPS://app.example.com/api/v1/auth/github/callback",
    )
    try:
        settings = get_settings()
        assert settings.github_oauth_configured
    finally:
        get_settings.cache_clear()


# #179: relink_user evicts cached rate-limit entries and preserves active API keys
# only for workspaces that moved/merged (never keys from workspaces already left).
def test_relink_user_evicts_rl_cache_and_reassigns_active_api_keys() -> None:
    from datetime import UTC, datetime

    from app.models import ApiKey, User, Workspace, WorkspaceMember
    from app.routers.internal import relink_user
    from app.services.sessions import cache_rate_limit_user_id, get_cached_rate_limit_user_id
    from tests.helpers import sqlite_session_factory

    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            old = User(email="old-keys@example.com")
            new = User(email="new-keys@example.com", github_user_id="gh_keys")
            ws_moved = Workspace(name="Moved")
            ws_left = Workspace(name="AlreadyLeft")
            db.add_all([old, new, ws_moved, ws_left])
            db.flush()
            db.add(WorkspaceMember(workspace_id=ws_moved.id, user_id=old.id, role="admin"))
            active_moved = ApiKey(
                workspace_id=ws_moved.id,
                name="active",
                key_prefix="mtw_a",
                key_hash="hash_active",
                role="admin",
                created_by_user_id=old.id,
            )
            revoked_moved = ApiKey(
                workspace_id=ws_moved.id,
                name="revoked",
                key_prefix="mtw_r",
                key_hash="hash_revoked",
                role="admin",
                created_by_user_id=old.id,
                revoked_at=datetime.now(UTC),
            )
            orphan_left = ApiKey(
                workspace_id=ws_left.id,
                name="orphan",
                key_prefix="mtw_o",
                key_hash="hash_orphan",
                role="admin",
                created_by_user_id=old.id,
            )
            db.add_all([active_moved, revoked_moved, orphan_left])
            db.commit()

            token = "wos_relink_evict_test_token"
            cache_rate_limit_user_id(token, old.id)
            assert get_cached_rate_limit_user_id(token) == old.id

            result = relink_user(from_user_id=old.id, to_user_id=new.id, db=db)
            assert result["moved_memberships"] == 1
            assert result["reassigned_api_keys"] == 1
            assert get_cached_rate_limit_user_id(token) is None

            db.refresh(active_moved)
            db.refresh(revoked_moved)
            db.refresh(orphan_left)
            assert active_moved.created_by_user_id == new.id
            assert revoked_moved.created_by_user_id == old.id
            assert orphan_left.created_by_user_id == old.id
    finally:
        engine.dispose()


# #184: pin documented behavior that INTERNAL_API_TOKEN is owner-equivalent in prod
def test_internal_token_is_valid_in_production_and_rejects_bad_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.auth import is_valid_internal_token
    from app.config import get_settings

    _prod_env(monkeypatch)
    try:
        settings = get_settings()
        assert not settings.is_development
        assert is_valid_internal_token(settings.internal_api_token, settings) is True
        assert is_valid_internal_token("wrong-token", settings) is False
        assert is_valid_internal_token(None, settings) is False
    finally:
        get_settings.cache_clear()


# #180: create_invite requires a human principal (blocks workspace-scoped API keys)
def test_create_invite_rejects_api_key_principal() -> None:
    import uuid

    from fastapi.routing import APIRoute

    from app.auth import AuthPrincipal, require_human_principal
    from app.routers.sharing import router as sharing_router

    def _has_human_dep(dependant) -> bool:
        if dependant.call is require_human_principal:
            return True
        return any(_has_human_dep(sub) for sub in dependant.dependencies)

    invite_routes = [
        route
        for route in sharing_router.routes
        if isinstance(route, APIRoute)
        and route.path.endswith("/invites")
        and "POST" in route.methods
    ]
    assert len(invite_routes) == 1
    assert _has_human_dep(invite_routes[0].dependant)

    api_key_principal = AuthPrincipal(
        user=None,
        is_internal=False,
        api_key_workspace_id=uuid.uuid4(),
        role_hint="admin",
        auth_method="api_key",
    )
    with pytest.raises(HTTPException) as exc:
        require_human_principal(api_key_principal)
    assert exc.value.status_code == 403
