"""Tests for GitHub OAuth 2.0 flow, session cookies, email linking, and CSRF protection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth import AuthPrincipal, get_current_principal, upsert_github_user
from app.config import Settings, get_settings
from app.db import get_db
from app.models import User, UserSession, Workspace, WorkspaceMember
from app.routers import auth as auth_router
from app.services.sessions import create_session, lookup_session, revoke_session_by_token
from tests.helpers import sqlite_session_factory


def _make_test_app(settings: Settings, factory):
    app = FastAPI()
    app.include_router(auth_router.router)

    def _override_settings() -> Settings:
        return settings

    def _override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_settings] = _override_settings
    app.dependency_overrides[get_db] = _override_db

    @app.get("/protected")
    def protected_get(principal: AuthPrincipal = Depends(get_current_principal)):
        return {
            "user_id": str(principal.user_id),
            "github_user_id": principal.github_user_id,
            "email": principal.email,
        }

    @app.post("/protected")
    def protected_post(principal: AuthPrincipal = Depends(get_current_principal)):
        return {"ok": True, "user_id": str(principal.user_id)}

    return app


def _oauth_settings(**overrides) -> Settings:
    base = {
        "app_env": "development",
        "secret_key": "s" * 40,
        "internal_api_token": "test-internal-token",
        "frontend_url": "http://localhost:3000",
        "cors_origins": "http://localhost:3000,http://127.0.0.1:3000",
        "github_client_id": "gh-client-id",
        "github_client_secret": "gh-client-secret",
    }
    base.update(overrides)
    return Settings(**base)


def test_auth_status_and_unconfigured_login_returns_503() -> None:
    engine, factory = sqlite_session_factory()
    try:
        settings = _oauth_settings(github_client_id=None, github_client_secret=None)
        app = _make_test_app(settings, factory)
        with TestClient(app) as client:
            status_resp = client.get("/api/v1/auth/status")
            assert status_resp.status_code == 200
            assert status_resp.json() == {"github_oauth_enabled": False}

            login_resp = client.get("/api/v1/auth/github/login", follow_redirects=False)
            assert login_resp.status_code == 503
    finally:
        engine.dispose()


def test_github_oauth_full_roundtrip_and_logout(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, factory = sqlite_session_factory()
    try:
        settings = _oauth_settings()
        app = _make_test_app(settings, factory)

        monkeypatch.setattr(
            auth_router,
            "_exchange_github_code",
            lambda **kwargs: "gho_test_token",
        )
        monkeypatch.setattr(
            auth_router,
            "_fetch_github_identity",
            lambda token: (
                "1001",
                "octocat",
                "https://avatars.githubusercontent.com/u/1001",
                "octocat@example.com",
                True,
            ),
        )

        with TestClient(app) as client:
            # Open-redirect target must fall back to /dashboard
            start = client.get(
                "/api/v1/auth/github/login?next=//evil.example",
                follow_redirects=False,
            )
            assert start.status_code == 302
            loc = urlsplit(start.headers["location"])
            assert loc.netloc == "github.com"
            qs = parse_qs(loc.query)
            assert qs["code_challenge_method"] == ["S256"]
            assert qs["scope"] == ["read:user user:email"]
            assert qs["state"][0]

            # State mismatch must redirect to sign-in error and clear the state cookie
            bad_cb = client.get(
                "/api/v1/auth/github/callback?code=abc&state=wrong",
                follow_redirects=False,
            )
            assert bad_cb.status_code == 302
            assert "error=invalid_state" in bad_cb.headers["location"]

            # Re-initiate login because the failed callback cleared the single-use state cookie
            start2 = client.get(
                "/api/v1/auth/github/login?next=//evil.example",
                follow_redirects=False,
            )
            assert start2.status_code == 302
            state2 = parse_qs(urlsplit(start2.headers["location"]).query)["state"][0]

            # Valid callback provisions user, workspace, and HttpOnly session cookie
            cb = client.get(
                f"/api/v1/auth/github/callback?code=abc&state={state2}",
                follow_redirects=False,
            )
            assert cb.status_code == 302
            assert cb.headers["location"] == "http://localhost:3000/dashboard"
            raw_cookie = client.cookies.get(settings.session_cookie_name)
            assert raw_cookie and raw_cookie.startswith("wos_")

            # DB stores only hashed token, never raw cookie value
            with factory() as db:
                stored = db.scalar(select(UserSession))
                assert stored is not None
                assert stored.token_hash != raw_cookie
                assert stored.token_hash.startswith("v2$")
                assert len(db.scalars(select(Workspace)).all()) == 1
                assert len(db.scalars(select(WorkspaceMember)).all()) == 1

            # Authenticated GET succeeds
            me_resp = client.get("/protected")
            assert me_resp.status_code == 200
            assert me_resp.json()["github_user_id"] == "1001"
            assert me_resp.json()["email"] == "octocat@example.com"

            # Cookie-authenticated POST without allowed Origin fails closed (CSRF)
            csrf_missing = client.post("/protected")
            assert csrf_missing.status_code == 403

            csrf_evil = client.post("/protected", headers={"Origin": "https://evil.example"})
            assert csrf_evil.status_code == 403

            csrf_ok = client.post("/protected", headers={"Origin": "http://localhost:3000"})
            assert csrf_ok.status_code == 200

            # Logout revokes DB session and clears cookie
            logout_resp = client.post(
                "/api/v1/auth/logout",
                headers={"Origin": "http://localhost:3000"},
            )
            assert logout_resp.status_code == 200

            with factory() as db:
                assert lookup_session(db, raw_cookie) is None

            # Non-mtw_ Bearer token is rejected
            bearer_resp = client.get(
                "/protected",
                headers={"Authorization": "Bearer some-legacy-jwt"},
            )
            assert bearer_resp.status_code == 401
    finally:
        engine.dispose()


def test_email_selection_prefers_verified_and_falls_back_to_noreply() -> None:
    email, verified = auth_router._select_github_email(
        github_user_id="77",
        github_login="Ada",
        emails_payload=[
            {"email": "fake@example.com", "primary": True, "verified": False},
            {"email": "real@example.com", "primary": False, "verified": True},
        ],
    )
    assert email == "real@example.com"
    assert verified is True

    email2, verified2 = auth_router._select_github_email(
        github_user_id="77",
        github_login="Ada",
        emails_payload=[{"email": "unverified@example.com", "primary": True, "verified": False}],
    )
    assert email2 == "77+ada@users.noreply.github.com"
    assert verified2 is False


def test_upsert_github_user_links_only_verified_emails() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            existing = User(email="owner@example.com")
            db.add(existing)
            db.commit()

            # Unverified email must NOT attach to existing row
            unverified = upsert_github_user(
                db,
                github_user_id="gh_unverified",
                email="999+unv@users.noreply.github.com",
                email_verified=False,
                github_login="unv",
            )
            assert unverified.id != existing.id

            # Verified email links the unlinked existing row
            linked = upsert_github_user(
                db,
                github_user_id="gh_real",
                email="owner@example.com",
                email_verified=True,
                github_login="owner",
            )
            assert linked.id == existing.id
            assert linked.github_user_id == "gh_real"

            # Another GitHub user with the same verified email is rejected
            with pytest.raises(HTTPException) as exc:
                upsert_github_user(
                    db,
                    github_user_id="gh_hijack",
                    email="owner@example.com",
                    email_verified=True,
                    github_login="hijack",
                )
            assert exc.value.status_code == 401
    finally:
        engine.dispose()


def test_session_expiry_and_revocation() -> None:
    engine, factory = sqlite_session_factory()
    try:
        with factory() as db:
            user = User(email="s@example.com", github_user_id="s1")
            db.add(user)
            db.flush()
            sess, raw = create_session(db, user.id, ttl_days=1)
            db.commit()

            assert lookup_session(db, raw) is not None

            sess.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()
            assert lookup_session(db, raw) is None

            sess.expires_at = datetime.now(UTC) + timedelta(days=1)
            db.commit()
            assert revoke_session_by_token(db, raw) is True
            db.commit()
            assert lookup_session(db, raw) is None
    finally:
        engine.dispose()
