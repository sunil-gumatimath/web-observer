from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.models.entities import Snapshot
from app.routers import monitors, monitors_history
from app.schemas import MonitorUpdate
from app.services import bulk_import, storage
from app.services.pipeline import SNAPSHOT_DB_PREVIEW_CHARS


class _Scalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items


def test_update_monitor_rejects_non_http_url_for_non_readme_with_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id = uuid.uuid4()
    mon = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        name="Example",
        url="https://example.com/",
        mode="page_content",
        css_selector=None,
        schedule_interval_minutes=60,
        timezone="UTC",
        timeout_seconds=30,
        max_response_bytes=2_000_000,
        enabled=True,
        js_required=False,
        screenshots_enabled=False,
        config_version=1,
        brand=None,
    )
    monkeypatch.setattr(monitors, "_get_monitor", lambda *a, **k: mon)

    rollbacks = 0

    class _DB:
        def rollback(self):
            nonlocal rollbacks
            rollbacks += 1

        def commit(self):
            raise AssertionError("commit should not run on rejected url")

    body = MonitorUpdate.model_construct(url="vercel/next.js")
    body.model_fields_set.add("url")
    with pytest.raises(HTTPException) as exc:
        monitors.update_monitor(
            ws_id,
            mon.id,
            body,
            _DB(),  # type: ignore[arg-type]
            SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com"),  # type: ignore[arg-type]
            SimpleNamespace(id=ws_id, plan="free"),  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 422
    assert rollbacks == 1


def test_update_monitor_allows_readme_shorthand_when_mode_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id = uuid.uuid4()
    mon = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        name="Repo",
        url="https://github.com/vercel/next.js",
        mode="readme",
        css_selector=None,
        schedule_interval_minutes=60,
        timezone="UTC",
        timeout_seconds=30,
        max_response_bytes=2_000_000,
        enabled=True,
        js_required=False,
        screenshots_enabled=False,
        config_version=1,
        brand=None,
    )
    monkeypatch.setattr(monitors, "_get_monitor", lambda *a, **k: mon)
    monkeypatch.setattr(monitors, "write_audit", lambda *a, **k: None)
    monkeypatch.setattr(monitors, "enqueue_brand_enrichment_for", lambda *a, **k: None)

    class _DB:
        def add(self, obj):
            return None

        def commit(self):
            return None

        def refresh(self, obj):
            return None

        def rollback(self):
            return None

    body = MonitorUpdate.model_construct(url="facebook/react")
    body.model_fields_set.add("url")
    updated = monitors.update_monitor(
        ws_id,
        mon.id,
        body,
        _DB(),  # type: ignore[arg-type]
        SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com"),  # type: ignore[arg-type]
        SimpleNamespace(id=ws_id, plan="free"),  # type: ignore[arg-type]
    )
    assert updated.url == "https://github.com/facebook/react"


def test_get_snapshot_truncation_marker_boundary_without_text_object_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    exact_text = "x" * SNAPSHOT_DB_PREVIEW_CHARS
    over_text = "x" * (SNAPSHOT_DB_PREVIEW_CHARS + 1)

    monkeypatch.setattr(
        monitors_history,
        "presigned_get_url",
        lambda *a, **k: (_ for _ in ()).throw(storage.StorageError("local", "no s3")),
    )

    exact_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=None,
        content_hash="h1",
        normalized_text=exact_text,
        text_object_key=None,
        created_at=datetime.now(UTC),
    )
    db = MagicMock()
    db.scalar.return_value = exact_snap
    res_exact = monitors_history.get_snapshot(ws_id, snap_id, db, MagicMock())
    assert res_exact.normalized_text == exact_text
    assert "preview truncated" not in res_exact.normalized_text

    over_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=None,
        content_hash="h2",
        normalized_text=over_text,
        text_object_key=None,
        created_at=datetime.now(UTC),
    )
    db.scalar.return_value = over_snap
    res_over = monitors_history.get_snapshot(ws_id, snap_id, db, MagicMock())
    assert "preview truncated" in res_over.normalized_text

    miss_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=None,
        content_hash="h3",
        normalized_text=exact_text,
        text_object_key="workspaces/x/text.norm.txt",
        created_at=datetime.now(UTC),
    )
    db.scalar.return_value = miss_snap
    monkeypatch.setattr(monitors_history, "get_bytes", lambda key: None)
    res_miss = monitors_history.get_snapshot(ws_id, snap_id, db, MagicMock())
    assert "preview truncated" in res_miss.normalized_text


def test_delete_monitor_sweeps_orphaned_local_screenshots_when_run_id_null(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id = uuid.uuid4()
    mid = uuid.uuid4()
    shot_dir = tmp_path / "screenshots" / str(mid)
    shot_dir.mkdir(parents=True)
    orphan_file = shot_dir / f"{uuid.uuid4()}.png"
    orphan_file.write_bytes(b"png")

    monkeypatch.setattr(storage, "_use_local", lambda: True)
    monkeypatch.setattr(storage, "_local_root", lambda: tmp_path)
    monkeypatch.setattr(
        monitors,
        "_get_monitor",
        lambda *a, **k: SimpleNamespace(id=mid, name="m", brand=None),
    )
    monkeypatch.setattr(monitors, "write_audit", lambda *a, **k: None)

    snapshots = [SimpleNamespace(raw_object_key=None, text_object_key=None, run_id=None)]

    class _DB:
        def scalars(self, stmt):
            return _Scalars(snapshots)

        def execute(self, stmt, **kw):
            return None

        def expunge_all(self):
            return None

        def commit(self):
            return None

    monitors.delete_monitor(
        ws_id,
        mid,
        _DB(),  # type: ignore[arg-type]
        SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com"),  # type: ignore[arg-type]
        SimpleNamespace(id=ws_id),  # type: ignore[arg-type]
    )
    assert not orphan_file.exists()


def test_bulk_import_defaults_zero_guard_extra_fields_and_empty_csv_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        bulk_import, "get_plan", lambda ws: SimpleNamespace(name="free", min_interval_minutes=15)
    )
    monkeypatch.setattr(bulk_import, "validate_url_for_fetch", lambda *a, **k: None)
    monkeypatch.setattr(bulk_import, "assert_can_create_monitor", lambda *a, **k: None)

    added: list[object] = []

    class _DB:
        def scalars(self, stmt):
            return _Scalars([])

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            added.append(obj)

        def flush(self):
            return None

    ws = SimpleNamespace(id=uuid.uuid4(), plan="free")
    rows = [
        {
            "name": "Price default",
            "url": "https://example.com/price",
            "mode": "product_price",
            "ignore_selectors": "  ",
            "ignore_regexes": "",
            "tags": ["Pricing", " competitors "],
            "watch_note": "Watch pro tier",
            "semantic_trigger": "Price rises",
            "timezone": "Europe/Berlin",
            "screenshots_enabled": True,
        },
        {
            "name": "Zero interval",
            "url": "https://example.com/zero",
            "mode": "page_content",
            "schedule_interval_minutes": 0,
        },
    ]

    res = bulk_import.import_monitors(_DB(), ws, rows)  # type: ignore[arg-type]
    assert len(res.created) == 1
    assert len(res.errors) == 1
    assert res.errors[0]["row"] == "1"
    assert "interval must be >= 15" in res.errors[0]["error"]

    from app.models import Monitor

    created_mon = next(o for o in added if isinstance(o, Monitor))
    assert created_mon.schedule_interval_minutes == 1440
    assert created_mon.base_interval_minutes == 1440
    assert created_mon.timezone == "Europe/Berlin"
    assert created_mon.watch_note == "Watch pro tier"
    assert created_mon.semantic_trigger == "Price rises"
    assert created_mon.tags == ["pricing", "competitors"]
    assert created_mon.screenshots_enabled is True
    assert created_mon.ignore_selectors is None
    assert created_mon.ignore_regexes is None
