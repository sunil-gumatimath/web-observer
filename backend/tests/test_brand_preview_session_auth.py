"""A signed-in workspace member must be able to load a re-hosted brand preview.

Regression guard for the branch where ``/public/assets/brand-assets/<id>/preview.png``
was authorized by the session cookie but the helper called the
``get_current_principal`` dependency positionally, which raised
``AttributeError`` inside the request and turned every preview into a 403.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.db import get_db
from app.models import Monitor, User, Workspace
from app.rate_limit import limiter
from app.routers import sharing

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeResult:
    def __init__(self, row: object) -> None:
        self._row = row

    def first(self) -> object:
        return self._row


class _FakeDB:
    """Only the calls the preview authorization path makes."""

    def __init__(self, monitor: Monitor, membership_row: object) -> None:
        self.monitor = monitor
        self.membership_row = membership_row
        self.get_calls: list[object] = []

    def get(self, _model: object, ident: object) -> object:
        self.get_calls.append(ident)
        return self.monitor

    def execute(self, *_args: object, **_kwargs: object) -> _FakeResult:
        return _FakeResult(self.membership_row)


def _request(cookie_value: str | None, path: str) -> Request:
    headers = [(b"cookie", f"wo_session={cookie_value}".encode())] if cookie_value else []
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": headers,
            "query_string": b"",
        }
    )


def _monitor() -> Monitor:
    return Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Example",
        url="https://example.com",
        mode="page_content",
        schedule_interval_minutes=60,
        next_run_at=datetime.now(UTC),
    )


def _user() -> User:
    return User(id=uuid.uuid4(), email="member@example.com")


def _preview_key(monitor: Monitor) -> str:
    return f"brand-assets/{monitor.id}/preview.png"


def _token_preview_key(monitor: Monitor) -> str:
    return f"brand-assets/{monitor.id}/preview-abc123def456.png"


def test_session_member_is_authorized(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = _monitor()
    user = _user()
    db = _FakeDB(monitor, (Workspace(id=monitor.workspace_id, name="Team"), "member"))
    monkeypatch.setattr(
        "app.services.sessions.lookup_session",
        lambda _db, _raw: (object(), user),
    )

    request = _request("wos_valid", f"/api/v1/public/assets/{_preview_key(monitor)}")

    assert sharing._session_allows_brand_preview(request, db, _preview_key(monitor)) is True


def test_no_cookie_is_rejected_without_touching_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor = _monitor()
    db = _FakeDB(monitor, (Workspace(id=monitor.workspace_id, name="Team"), "owner"))
    calls: list[object] = []

    def _lookup(_db: object, raw: object) -> object:
        calls.append(raw)
        return (object(), _user())

    monkeypatch.setattr("app.services.sessions.lookup_session", _lookup)

    assert (
        sharing._session_allows_brand_preview(_request(None, "/x"), db, _preview_key(monitor))
        is False
    )
    assert calls == []


def test_unknown_session_token_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = _monitor()
    db = _FakeDB(monitor, (Workspace(id=monitor.workspace_id, name="Team"), "owner"))
    monkeypatch.setattr("app.services.sessions.lookup_session", lambda _db, _raw: None)

    assert (
        sharing._session_allows_brand_preview(_request("wos_gone", "/x"), db, _preview_key(monitor))
        is False
    )


def test_non_member_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = _monitor()
    db = _FakeDB(monitor, None)
    monkeypatch.setattr(
        "app.services.sessions.lookup_session",
        lambda _db, _raw: (object(), _user()),
    )

    assert (
        sharing._session_allows_brand_preview(
            _request("wos_valid", "/x"), db, _preview_key(monitor)
        )
        is False
    )


def test_only_preview_objects_reach_the_session_path() -> None:
    assert (
        sharing._session_allows_brand_preview(
            _request("wos_valid", "/x"), None, "brand-assets/x/logo.png"
        )
        is False
    )
    assert (
        sharing._session_allows_brand_preview(
            _request("wos_valid", "/x"), None, "screenshots/a/b.png"
        )
        is False
    )


def _preview_client(db: object) -> TestClient:
    """A router-only app: no lifespan means no database bootstrap in tests."""

    test_app = FastAPI()
    test_app.state.limiter = limiter
    test_app.include_router(sharing.router)

    def _override_db():
        yield db

    test_app.dependency_overrides[get_db] = _override_db
    return TestClient(test_app)


def test_public_asset_endpoint_serves_preview_to_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor = _monitor()
    user = _user()
    db = _FakeDB(monitor, (Workspace(id=monitor.workspace_id, name="Team"), "member"))
    monkeypatch.setattr("app.services.sessions.lookup_session", lambda _db, _raw: (object(), user))
    monkeypatch.setattr(sharing, "get_bytes", lambda _key: PNG_BYTES)

    client = _preview_client(db)
    client.cookies.set("wo_session", "wos_valid")
    response = client.get(f"/api/v1/public/assets/{_preview_key(monitor)}")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_public_asset_endpoint_rejects_anonymous_preview_requests() -> None:
    monitor = _monitor()
    db = _FakeDB(monitor, (Workspace(id=monitor.workspace_id, name="Team"), "member"))

    response = _preview_client(db).get(f"/api/v1/public/assets/{_preview_key(monitor)}")

    assert response.status_code == 403


def test_session_member_is_authorized_for_token_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor = _monitor()
    user = _user()
    key = _token_preview_key(monitor)
    db = _FakeDB(monitor, (Workspace(id=monitor.workspace_id, name="Team"), "member"))
    monkeypatch.setattr("app.services.sessions.lookup_session", lambda _db, _raw: (object(), user))
    monkeypatch.setattr(sharing, "get_bytes", lambda _key: PNG_BYTES)

    assert sharing._session_allows_brand_preview(_request("wos_valid", "/x"), db, key) is True

    client = _preview_client(db)
    client.cookies.set("wo_session", "wos_valid")
    response = client.get(f"/api/v1/public/assets/{key}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"


def test_share_token_is_authorized_for_token_and_legacy_previews() -> None:
    monitor = _monitor()

    class _ShareDB:
        def scalar(self, *_args: object, **_kwargs: object) -> object:
            return type(
                "_Row",
                (),
                {
                    "enabled": True,
                    "expires_at": datetime.now(UTC) + timedelta(hours=1),
                    "monitor_id": monitor.id,
                },
            )()

    db = _ShareDB()
    assert sharing._share_token_allows_brand_preview(db, _preview_key(monitor), "tok") is True
    assert sharing._share_token_allows_brand_preview(db, _token_preview_key(monitor), "tok") is True
    assert (
        sharing._share_token_allows_brand_preview(db, f"brand-assets/{monitor.id}/logo.png", "tok")
        is False
    )
