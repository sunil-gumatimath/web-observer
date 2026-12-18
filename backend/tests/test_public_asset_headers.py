from __future__ import annotations

from unittest.mock import patch

from starlette.requests import Request

from app.routers.sharing import get_public_brand_asset

_SVG_WITH_SCRIPT = (
    b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(document.domain)</script></svg>'
)


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/public/assets/brand-assets/x/logo.svg",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
            "scheme": "http",
            "query_string": b"",
        }
    )


def test_public_asset_serves_active_svg_as_inert_download():
    """A re-hosted SVG must not execute in the application origin."""
    with patch("app.routers.sharing.get_bytes", return_value=_SVG_WITH_SCRIPT):
        response = get_public_brand_asset(_request(), "brand-assets/x/logo.svg")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    assert response.headers["content-disposition"] == "attachment"
    assert "sandbox" in response.headers["content-security-policy"]
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "public, max-age=86400"


def test_brand_asset_allowed_scopes_strictly_to_brand_assets():
    from app.services.branding import brand_asset_allowed

    assert brand_asset_allowed("brand-assets/x/logo.png") is True
    assert brand_asset_allowed("screenshots/mon/run.png") is False
    assert brand_asset_allowed("workspaces/ws/raw.html") is False
    assert brand_asset_allowed("brand-assets/../screenshots/mon/run.png") is False
    assert brand_asset_allowed("brand-assets//logo.png") is False
    assert brand_asset_allowed("/brand-assets/x/logo.png") is False
    assert brand_asset_allowed("") is False
    assert brand_asset_allowed(None) is False


def _sqlite_session_factory():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


def test_screenshot_asset_access_controls(monkeypatch):
    import time
    import uuid
    from datetime import UTC, datetime, timedelta

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.models import Monitor, ShareLink, Workspace
    from app.routers import sharing
    from app.services.branding import sign_screenshot_asset_url
    from app.services.tokens import hash_token

    png_bytes = b"\x89PNG\r\n\x1a\nfake"
    mon_id = uuid.uuid4()
    other_mon_id = uuid.uuid4()
    run_id = uuid.uuid4()
    key = f"screenshots/{mon_id}/{run_id}.png"
    other_key = f"screenshots/{other_mon_id}/{run_id}.png"

    monkeypatch.setattr(
        sharing,
        "get_bytes",
        lambda k: png_bytes if k in (key, other_key) else None,
    )

    engine, factory = _sqlite_session_factory()
    try:
        with factory() as db:
            ws = Workspace(name="Test WS")
            db.add(ws)
            db.flush()
            mon = Monitor(
                id=mon_id,
                workspace_id=ws.id,
                name="Shot Mon",
                url="https://example.com",
                mode="visual",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
            )
            other_mon = Monitor(
                id=other_mon_id,
                workspace_id=ws.id,
                name="Other Mon",
                url="https://other.example.com",
                mode="visual",
                schedule_interval_minutes=60,
                timezone="UTC",
                next_run_at=datetime.now(UTC),
                enabled=True,
                config_version=1,
            )
            db.add_all([mon, other_mon])
            db.flush()

            from app.models import ChangeEvent, MonitorRun, Snapshot

            run = MonitorRun(
                id=run_id,
                workspace_id=ws.id,
                monitor_id=mon_id,
                config_version=1,
                idempotency_key=f"shot-test:{run_id}",
                scheduled_at=datetime.now(UTC),
                status="succeeded",
            )
            snap = Snapshot(
                workspace_id=ws.id,
                monitor_id=mon_id,
                run_id=run_id,
                content_hash="a" * 64,
                normalized_text="after",
            )
            db.add_all([run, snap])
            db.flush()
            db.add(
                ChangeEvent(
                    workspace_id=ws.id,
                    monitor_id=mon_id,
                    run_id=run_id,
                    new_snapshot_id=snap.id,
                    new_hash="a" * 64,
                    is_noise=False,
                    diff_summary="changed",
                )
            )
            valid_token = "share-valid-token"
            disabled_token = "share-disabled-token"
            expired_token = "share-expired-token"
            db.add_all(
                [
                    ShareLink(
                        workspace_id=ws.id,
                        monitor_id=mon_id,
                        token_hash=hash_token(valid_token),
                        token_prefix=valid_token[:8],
                        enabled=True,
                        expires_at=datetime.now(UTC) + timedelta(days=1),
                    ),
                    ShareLink(
                        workspace_id=ws.id,
                        monitor_id=mon_id,
                        token_hash=hash_token(disabled_token),
                        token_prefix=disabled_token[:8],
                        enabled=False,
                        expires_at=datetime.now(UTC) + timedelta(days=1),
                    ),
                    ShareLink(
                        workspace_id=ws.id,
                        monitor_id=mon_id,
                        token_hash=hash_token(expired_token),
                        token_prefix=expired_token[:8],
                        enabled=True,
                        expires_at=datetime.now(UTC) - timedelta(minutes=5),
                    ),
                ]
            )
            db.commit()

        test_app = FastAPI()
        test_app.include_router(sharing.router)

        def _override_db():
            with factory() as session:
                yield session

        test_app.dependency_overrides[get_db] = _override_db

        with TestClient(test_app) as client:
            # 1. Unauthenticated access to screenshots/ is denied.
            resp = client.get(f"/api/v1/public/assets/{key}")
            assert resp.status_code == 403

            # 2. Valid HMAC-signed URL succeeds with private cache headers.
            signed_url = sign_screenshot_asset_url(key, expires_in=300)
            resp = client.get(signed_url)
            assert resp.status_code == 200
            assert resp.content == png_bytes
            assert resp.headers["cache-control"] == "private, no-store"
            assert resp.headers["content-disposition"] == "attachment"
            assert "sandbox" in resp.headers["content-security-policy"]
            assert resp.headers["x-content-type-options"] == "nosniff"

            # 3. Expired HMAC-signed URL is rejected.
            base_path, query = signed_url.split("?", 1)
            params = dict(part.split("=", 1) for part in query.split("&"))
            expired_ts = int(time.time()) - 10
            from app.services.branding import _screenshot_hmac

            expired_sig = _screenshot_hmac(key, expired_ts)
            resp = client.get(f"{base_path}?exp={expired_ts}&sig={expired_sig}")
            assert resp.status_code == 403

            # 4. Tampered signature or tampered expiration is rejected.
            bad_sig = ("0" if params["sig"][0] != "0" else "1") + params["sig"][1:]
            resp = client.get(f"{base_path}?exp={params['exp']}&sig={bad_sig}")
            assert resp.status_code == 403
            resp = client.get(f"{base_path}?exp={int(params['exp']) + 10}&sig={params['sig']}")
            assert resp.status_code == 403

            # 5. Signature minted for key A cannot be replayed against key B.
            resp = client.get(f"/api/v1/public/assets/{other_key}?{query}")
            assert resp.status_code == 403

            # 6. Valid share token for matching monitor grants access; wrong/disabled/expired fail.
            resp = client.get(f"/api/v1/public/assets/{key}?share_token={valid_token}")
            assert resp.status_code == 200
            assert resp.content == png_bytes
            assert resp.headers["cache-control"] == "private, no-store"

            resp = client.get(f"/api/v1/public/assets/{other_key}?share_token={valid_token}")
            assert resp.status_code == 403

            for bad_token in (disabled_token, expired_token, "unknown-token"):
                resp = client.get(f"/api/v1/public/assets/{key}?share_token={bad_token}")
                assert resp.status_code == 403

            # 7. Non-asset prefixes remain 404.
            resp = client.get("/api/v1/public/assets/workspaces/ws/secret.html")
            assert resp.status_code == 404

            # 8. Malformed expiry strings (Unicode digits or overlong decimals) return 403, not 500.
            for bad_exp in ("²", "9" * 5000):
                resp = client.get(f"{base_path}?exp={bad_exp}&sig={params['sig']}")
                assert resp.status_code == 403
    finally:
        engine.dispose()
