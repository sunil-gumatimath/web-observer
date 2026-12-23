from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.entities import Snapshot
from app.routers.monitors_history import get_snapshot, get_snapshot_raw
from app.services.storage import StorageError


def test_get_snapshot_screenshots_fallback():
    ws_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    run_id = uuid.uuid4()

    mock_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=run_id,
        content_hash="abcd",
        normalized_text="ahash:0000\nsha256:1234",
        raw_object_key="screenshots/test.png",
        content_type="image/png",
        byte_size=1024,
        created_at=datetime.now(UTC),
    )

    db = MagicMock()
    db.scalar.return_value = mock_snap

    with patch(
        "app.routers.monitors_history.presigned_get_url", side_effect=StorageError("local", "no s3")
    ):
        res = get_snapshot(
            workspace_id=ws_id,
            snapshot_id=snap_id,
            db=db,
            _workspace=MagicMock(),
        )

    assert res.run_id == run_id
    assert res.raw_download_url is not None
    assert res.raw_download_url.startswith("/api/v1/public/assets/screenshots/test.png?")
    from urllib.parse import parse_qs, urlparse

    from app.services.branding import verify_screenshot_signature

    parsed = urlparse(res.raw_download_url)
    qs = parse_qs(parsed.query)
    assert verify_screenshot_signature(
        "screenshots/test.png",
        exp=qs.get("exp", [None])[0],
        sig=qs.get("sig", [None])[0],
    )
    assert res.normalized_text == "ahash:0000\nsha256:1234"


def test_get_snapshot_image_content_type_fallback_is_signed():
    from urllib.parse import parse_qs, urlparse

    from app.services.branding import verify_screenshot_signature

    ws_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    run_id = uuid.uuid4()

    mock_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=run_id,
        content_hash="abcd",
        normalized_text="ahash:0000",
        raw_object_key="workspaces/raw.png",
        content_type="image/png",
        byte_size=512,
        created_at=datetime.now(UTC),
    )

    db = MagicMock()
    db.scalar.return_value = mock_snap

    with patch(
        "app.routers.monitors_history.presigned_get_url", side_effect=StorageError("local", "no s3")
    ):
        res = get_snapshot(
            workspace_id=ws_id,
            snapshot_id=snap_id,
            db=db,
            _workspace=MagicMock(),
        )

    expected_key = f"screenshots/{mon_id}/{run_id}.png"
    assert res.raw_download_url is not None
    assert res.raw_download_url.startswith(f"/api/v1/public/assets/{expected_key}?")
    qs = parse_qs(urlparse(res.raw_download_url).query)
    assert verify_screenshot_signature(
        expected_key,
        exp=qs.get("exp", [None])[0],
        sig=qs.get("sig", [None])[0],
    )


def test_get_snapshot_raw_fallback():
    ws_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    run_id = uuid.uuid4()

    mock_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=run_id,
        content_hash="abcd",
        normalized_text="Hello world",
        raw_object_key="workspaces/raw.html",
        content_type="text/html",
        byte_size=500,
        created_at=datetime.now(UTC),
    )

    db = MagicMock()
    db.scalar.return_value = mock_snap

    with patch(
        "app.routers.monitors_history.presigned_get_url", side_effect=StorageError("local", "no s3")
    ):
        res = get_snapshot(
            workspace_id=ws_id,
            snapshot_id=snap_id,
            db=db,
            _workspace=MagicMock(),
        )

    assert res.raw_download_url == f"/api/v1/workspaces/{ws_id}/snapshots/{snap_id}/raw"


def test_get_snapshot_raw_endpoint_serves_bytes():
    ws_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    run_id = uuid.uuid4()

    mock_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=run_id,
        content_hash="abcd",
        normalized_text="test",
        raw_object_key="workspaces/raw.html",
        content_type="text/html; charset=utf-8",
        byte_size=12,
        created_at=datetime.now(UTC),
    )

    db = MagicMock()
    db.scalar.return_value = mock_snap

    with patch("app.routers.monitors_history.get_bytes", return_value=b"<html></html>"):
        response = get_snapshot_raw(
            workspace_id=ws_id,
            snapshot_id=snap_id,
            db=db,
            _workspace=MagicMock(),
        )

    assert response.body == b"<html></html>"
    assert response.media_type == "text/html; charset=utf-8"
    # Upstream HTML must never execute in the app origin.
    assert response.headers["content-disposition"] == f'attachment; filename="snapshot-{snap_id}"'
    assert "sandbox" in response.headers["content-security-policy"]
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


def test_get_snapshot_raw_endpoint_404_when_missing():
    ws_id = uuid.uuid4()
    snap_id = uuid.uuid4()

    db = MagicMock()
    db.scalar.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        get_snapshot_raw(
            workspace_id=ws_id,
            snapshot_id=snap_id,
            db=db,
            _workspace=MagicMock(),
        )
    assert exc_info.value.status_code == 404


def test_get_change_visual_diff_and_previous_run_id():
    from app.models.entities import ChangeEvent, Monitor
    from app.routers.monitors_history import get_change

    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    change_id = uuid.uuid4()
    prev_run_id = uuid.uuid4()
    curr_run_id = uuid.uuid4()
    prev_snap_id = uuid.uuid4()
    curr_snap_id = uuid.uuid4()

    mock_change = ChangeEvent(
        id=change_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=curr_run_id,
        previous_snapshot_id=prev_snap_id,
        new_snapshot_id=curr_snap_id,
        previous_hash="hash1",
        new_hash="hash2",
        diff_summary="Visual change detected",
        created_at=datetime.now(UTC),
    )
    mock_monitor = Monitor(
        id=mon_id,
        workspace_id=ws_id,
        name="Visual Test",
        url="https://example.com",
        mode="visual",
    )
    mock_prev_snap = Snapshot(
        id=prev_snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=prev_run_id,
        content_hash="hash1",
        normalized_text="ahash:0000\nphash:" + "aa" * 32,
        created_at=datetime.now(UTC),
    )
    mock_curr_snap = Snapshot(
        id=curr_snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=curr_run_id,
        content_hash="hash2",
        normalized_text="ahash:0000\nphash:" + "ff" * 32,
        created_at=datetime.now(UTC),
    )

    db = MagicMock()
    db.scalar.return_value = mock_change

    def mock_get(entity_class, entity_id):
        if entity_class == Snapshot:
            if entity_id == prev_snap_id:
                return mock_prev_snap
            if entity_id == curr_snap_id:
                return mock_curr_snap
        elif entity_class == Monitor and entity_id == mon_id:
            return mock_monitor
        return None

    db.get.side_effect = mock_get

    res = get_change(
        workspace_id=ws_id,
        change_id=change_id,
        db=db,
        _workspace=MagicMock(),
    )

    assert res.previous_run_id == prev_run_id
    assert res.run_id == curr_run_id
    assert res.mode == "visual"
    assert "previous phash:" in res.diff
    assert "distance:" in res.diff


def test_ask_change_checks_llm_api_key_before_fetching_snapshot_blobs(monkeypatch):
    from types import SimpleNamespace

    from starlette.requests import Request

    from app.routers import monitors_history as monitors_router
    from app.routers.monitors_history import AskChangeIn, ask_change

    ws_id = uuid.uuid4()
    change_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        ai_summaries_enabled=True,
        plan="pro",
        llm_provider=None,
        llm_api_key_encrypted=None,
        llm_model=None,
    )
    settings = SimpleNamespace(
        ai_summaries_enabled=True,
        llm_api_key=None,
    )

    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.usage.assert_can_use_ai", lambda db, workspace: None)
    monkeypatch.setattr("app.services.ai_summary.workspace_llm_config", lambda workspace: None)
    monkeypatch.setattr(
        monitors_router,
        "get_change",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("get_change must not fetch snapshot blobs before llm_api_key check")
        ),
    )

    req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/workspaces/{ws_id}/changes/{change_id}/ask-ai",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
            "scheme": "http",
            "query_string": b"",
        }
    )

    with pytest.raises(HTTPException) as exc_info:
        ask_change(
            request=req,
            workspace_id=ws_id,
            change_id=change_id,
            body=AskChangeIn(prompt="What changed?"),
            db=MagicMock(),
            workspace=ws,  # type: ignore[arg-type]
        )
    assert exc_info.value.status_code == 409
    assert "No LLM API key is configured" in exc_info.value.detail


def test_ask_change_validates_workspace_llm_config_before_fetching_blobs(monkeypatch):
    from types import SimpleNamespace

    from starlette.requests import Request

    from app.routers import monitors_history as monitors_router
    from app.routers.monitors_history import AskChangeIn, ask_change

    ws_id = uuid.uuid4()
    change_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, ai_summaries_enabled=True, plan="pro")
    settings = SimpleNamespace(ai_summaries_enabled=True, llm_api_key="sk-server")

    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.usage.assert_can_use_ai", lambda db, workspace: None)
    monkeypatch.setattr(
        "app.services.ai_summary.workspace_llm_config",
        lambda workspace: (_ for _ in ()).throw(ValueError("bad provider")),
    )
    monkeypatch.setattr(
        monitors_router,
        "get_change",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("get_change must not run when workspace LLM config is invalid")
        ),
    )

    req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/workspaces/{ws_id}/changes/{change_id}/ask-ai",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
            "scheme": "http",
            "query_string": b"",
        }
    )

    with pytest.raises(HTTPException) as exc_info:
        ask_change(
            request=req,
            workspace_id=ws_id,
            change_id=change_id,
            body=AskChangeIn(prompt="What changed?"),
            db=MagicMock(),
            workspace=ws,  # type: ignore[arg-type]
        )
    assert exc_info.value.status_code == 422


def test_visual_change_and_runs_return_signed_screenshot_urls():
    from urllib.parse import parse_qs, urlparse

    from app.models.entities import ChangeEvent, Monitor, MonitorRun
    from app.routers.monitors_history import get_change, list_changes, list_runs
    from app.services.branding import verify_screenshot_signature

    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    prev_run_id = uuid.uuid4()
    new_run_id = uuid.uuid4()
    prev_snap_id = uuid.uuid4()
    new_snap_id = uuid.uuid4()
    change_id = uuid.uuid4()
    now = datetime.now(UTC)

    monitor = Monitor(
        id=mon_id,
        workspace_id=ws_id,
        name="Visual Mon",
        url="https://example.com",
        mode="visual",
        schedule_interval_minutes=60,
        timezone="UTC",
        next_run_at=now,
        enabled=True,
        config_version=1,
        screenshots_enabled=True,
    )
    prev_snap = Snapshot(
        id=prev_snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=prev_run_id,
        content_hash="prev",
        normalized_text="phash:0000\nahash:0000\nsha256:1111\nsize:1280x720",
        raw_object_key=f"screenshots/{mon_id}/{prev_run_id}.png",
        content_type="image/png",
        byte_size=100,
        created_at=now,
    )
    new_snap = Snapshot(
        id=new_snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=new_run_id,
        content_hash="new",
        normalized_text="phash:ffff\nahash:ffff\nsha256:2222\nsize:1280x720",
        raw_object_key=f"screenshots/{mon_id}/{new_run_id}.png",
        content_type="image/png",
        byte_size=100,
        created_at=now,
    )
    change = ChangeEvent(
        id=change_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=new_run_id,
        previous_snapshot_id=prev_snap_id,
        new_snapshot_id=new_snap_id,
        previous_hash="prev",
        new_hash="new",
        diff_summary="visual diff",
        created_at=now,
    )
    run_row = MonitorRun(
        id=new_run_id,
        monitor_id=mon_id,
        workspace_id=ws_id,
        config_version=1,
        status="succeeded",
        attempt=1,
        scheduled_at=now,
        created_at=now,
    )

    db = MagicMock()
    db.scalar.return_value = change

    def _get(model, pk):
        if model is Snapshot and pk == prev_snap_id:
            return prev_snap
        if model is Snapshot and pk == new_snap_id:
            return new_snap
        if model is Monitor and pk == mon_id:
            return monitor
        return None

    db.get.side_effect = _get

    with (
        patch(
            "app.routers.monitors_history.presigned_get_url",
            side_effect=StorageError("local", "no s3"),
        ),
        patch("app.routers.monitors_history.get_bytes", return_value=None),
    ):
        detail = get_change(workspace_id=ws_id, change_id=change_id, db=db, _workspace=MagicMock())

    assert detail.screenshot_url is not None
    assert detail.previous_screenshot_url is not None
    for url, expected_key in (
        (detail.screenshot_url, f"screenshots/{mon_id}/{new_run_id}.png"),
        (detail.previous_screenshot_url, f"screenshots/{mon_id}/{prev_run_id}.png"),
    ):
        qs = parse_qs(urlparse(url).query)
        assert verify_screenshot_signature(
            expected_key,
            exp=qs.get("exp", [None])[0],
            sig=qs.get("sig", [None])[0],
        )

    db2 = MagicMock()
    db2.scalar.return_value = monitor
    db2.scalars.return_value.all.side_effect = [[run_row], [change]]
    runs_out = list_runs(
        workspace_id=ws_id, monitor_id=mon_id, db=db2, _workspace=MagicMock(), limit=50
    )
    changes_out = list_changes(
        workspace_id=ws_id, monitor_id=mon_id, db=db2, _workspace=MagicMock(), limit=50
    )
    assert runs_out[0].screenshot_url is not None
    assert "sig=" in runs_out[0].screenshot_url
    assert changes_out[0].screenshot_url is not None
    assert "sig=" in changes_out[0].screenshot_url

    # Historical screenshot keys remain signed even if screenshots_enabled is toggled off later.
    monitor.mode = "page_content"
    monitor.screenshots_enabled = False
    with (
        patch(
            "app.routers.monitors_history.presigned_get_url",
            side_effect=StorageError("local", "no s3"),
        ),
        patch("app.routers.monitors_history.get_bytes", return_value=None),
    ):
        hist_detail = get_change(
            workspace_id=ws_id, change_id=change_id, db=db, _workspace=MagicMock()
        )
    assert hist_detail.screenshot_url is not None
    assert "sig=" in hist_detail.screenshot_url
    assert hist_detail.previous_screenshot_url is not None
    assert "sig=" in hist_detail.previous_screenshot_url
