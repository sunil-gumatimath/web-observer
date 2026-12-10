"""TDD tests for Tier 2.3: visual ignore-region masks and pixel-diff overlay."""

from __future__ import annotations

import io
import json
import tempfile
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

from app.models.entities import ChangeEvent, Monitor, MonitorRun, Snapshot
from app.services import pipeline, retention, storage, visual


def _make_png(
    width: int,
    height: int,
    color: tuple[int, int, int],
    patch_box: tuple[int, int, int, int] | None = None,
    patch_color: tuple[int, int, int] = (0, 0, 255),
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    if patch_box is not None:
        x0, y0, x1, y1 = patch_box
        for x in range(x0, x1):
            for y in range(y0, y1):
                img.putpixel((x, y), patch_color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1) Visual ignore_selectors masks
# ---------------------------------------------------------------------------


def test_visual_capture_and_cli_support_ignore_selectors(monkeypatch) -> None:
    from app.services import playwright_job

    seen_cmd: list[str] = []

    def _fake_run(cmd, **kwargs):
        seen_cmd.extend(cmd)
        out_idx = cmd.index("--out") + 1
        meta_idx = cmd.index("--meta") + 1
        png = _make_png(16, 16, (255, 255, 255))
        with open(cmd[out_idx], "wb") as f:
            f.write(png)
        with open(cmd[meta_idx], "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ok": True,
                    "ahash": "00" * 8,
                    "phash": "00" * 32,
                    "sha256": "aa",
                    "width": 16,
                    "height": 16,
                },
                f,
            )
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.delenv("WEB_OBSERVER_PLAYWRIGHT_INLINE", raising=False)
    monkeypatch.delenv("WEB_OBSERVER_PLAYWRIGHT_CHILD", raising=False)
    monkeypatch.setattr(
        visual, "validate_url_for_fetch", lambda u, resolve_dns=True: SimpleNamespace(url=u)
    )
    monkeypatch.setattr(visual.subprocess, "run", _fake_run)

    visual.capture_screenshot(
        "https://example.com",
        ignore_selectors=[".cookie-banner", "#live-clock"],
    )
    idxs = [i for i, tok in enumerate(seen_cmd) if tok == "--ignore-selector"]
    assert [seen_cmd[i + 1] for i in idxs] == [".cookie-banner", "#live-clock"]

    called: dict[str, object] = {}

    def _fake_capture(url: str, **kwargs: object):
        called.update(kwargs)
        return SimpleNamespace(
            png_bytes=b"png",
            ahash="aa",
            phash="bb",
            sha256="cc",
            width=1,
            height=1,
            status_code=200,
            html=None,
            final_url=url,
        )

    monkeypatch.setattr("app.services.visual.capture_screenshot", _fake_capture)
    with tempfile.TemporaryDirectory() as td:
        rc = playwright_job.main(
            [
                "screenshot",
                "--url",
                "https://example.com",
                "--out",
                f"{td}/out.png",
                "--meta",
                f"{td}/meta.json",
                "--ignore-selector",
                ".cookie-banner",
                "--ignore-selector",
                "#live-clock",
            ]
        )
    assert rc == 0
    assert called["ignore_selectors"] == [".cookie-banner", "#live-clock"]


def test_mask_ignore_selectors_evaluates_safely_with_caps() -> None:
    calls: list[tuple[str, object]] = []
    fake_page = SimpleNamespace(evaluate=lambda fn, arg=None: calls.append((fn, arg)))

    visual._mask_ignore_selectors(
        fake_page,
        [".ad", "x" * 301, "", ".clock"],
    )
    assert len(calls) == 1
    assert calls[0][1] == [".ad", ".clock"]


def test_browser_check_forwards_ignore_selectors_for_visual(monkeypatch) -> None:
    import app.workers.browser_checks as bc

    monitor = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        url="https://example.com/dash",
        mode="visual",
        js_required=True,
        css_selector="#main",
        wait_selector=None,
        ignore_selectors=[".cookie-banner", ".ads"],
        timeout_seconds=30,
        max_response_bytes=2_000_000,
    )
    run = SimpleNamespace(id=uuid.uuid4(), status="queued")
    captured: dict[str, object] = {}

    def _fake_capture(url: str, **kwargs: object):
        captured.update(kwargs)
        return SimpleNamespace(
            png_bytes=b"png",
            ahash="00" * 8,
            phash="00" * 32,
            sha256="aa",
            width=10,
            height=10,
            status_code=200,
            html=None,
            final_url=url,
        )

    def _fake_execute(run_id, fetch_fn, *, pre_run_hook=None, worker_label=""):
        fetch_fn(monitor, run)
        return SimpleNamespace(status="succeeded", change_id=None)

    monkeypatch.setattr("app.services.visual.capture_with_provider_fallback", _fake_capture)
    monkeypatch.setattr("app.services.visual.encode_bounded_screenshot", lambda b: (b, "image/png"))
    monkeypatch.setattr("app.services.storage.put_bytes", lambda **kw: None)
    monkeypatch.setattr(bc, "execute_monitored_run", _fake_execute)

    bc.run_browser_check.fn(str(run.id))
    assert captured["ignore_selectors"] == [".cookie-banner", ".ads"]


# ---------------------------------------------------------------------------
# 2) Pixel-diff overlay generation, storage, API URL, and retention
# ---------------------------------------------------------------------------


def test_build_visual_diff_png_highlights_changed_region_and_handles_equal_or_resized() -> None:
    before = _make_png(40, 40, (240, 240, 240))
    after = _make_png(
        40, 50, (240, 240, 240), patch_box=(10, 10, 20, 20), patch_color=(20, 20, 200)
    )

    assert visual.build_visual_diff_png(before, before) is None

    diff_bytes = visual.build_visual_diff_png(before, after)
    assert diff_bytes is not None
    with Image.open(io.BytesIO(diff_bytes)) as diff_img:
        assert diff_img.size == (40, 50)
        # Unchanged corner stays grey/neutral
        r0, g0, b0 = diff_img.convert("RGB").getpixel((2, 2))
        assert abs(r0 - g0) < 20
        # Changed patch highlighted predominantly red
        r1, g1, b1 = diff_img.convert("RGB").getpixel((15, 15))
        assert r1 > g1 + 60 and r1 > b1 + 20


def test_store_visual_diff_overlay_writes_diff_png(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(storage, "_use_local", lambda: True)
    monkeypatch.setattr(storage, "_local_root", lambda: tmp_path)

    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    prev_run_id = uuid.uuid4()
    new_run_id = uuid.uuid4()

    prev_png = _make_png(32, 32, (250, 250, 250))
    new_png = _make_png(32, 32, (250, 250, 250), patch_box=(4, 4, 16, 16), patch_color=(0, 0, 0))
    prev_key = f"screenshots/{mon_id}/{prev_run_id}.png"
    storage.put_bytes(key=prev_key, data=prev_png, content_type="image/png")

    monitor = Monitor(
        id=mon_id,
        workspace_id=ws_id,
        name="Landing visual",
        url="https://example.com",
        mode="visual",
        next_run_at=datetime.now(UTC),
    )
    run = MonitorRun(
        id=new_run_id,
        monitor_id=mon_id,
        workspace_id=ws_id,
        config_version=1,
        idempotency_key="k",
        scheduled_at=datetime.now(UTC),
        status="succeeded",
        attempt=1,
    )
    prev_snap = Snapshot(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=prev_run_id,
        content_hash="h1",
        raw_object_key=prev_key,
    )
    ctx = SimpleNamespace(prev_snapshot_id=prev_snap.id, prev_run=SimpleNamespace(id=prev_run_id))
    db = SimpleNamespace(get=lambda model, pk: prev_snap if pk == prev_snap.id else None)

    pipeline._store_visual_diff_overlay_by_ids(
        db,
        monitor_id=monitor.id,
        run_id=run.id,
        prev_snapshot_id=ctx.prev_snapshot_id,
        prev_run_id=ctx.prev_run.id,
        new_png=new_png,
    )
    diff_key = f"screenshots/{mon_id}/{new_run_id}.diff.png"
    assert storage.object_exists(diff_key) is True
    assert storage.get_bytes(diff_key) is not None


def test_get_change_exposes_diff_screenshot_url_when_diff_object_exists(
    tmp_path, monkeypatch
) -> None:
    from app.routers.monitors import get_change

    monkeypatch.setattr(storage, "_use_local", lambda: True)
    monkeypatch.setattr(storage, "_local_root", lambda: tmp_path)

    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    prev_run_id = uuid.uuid4()
    run_id = uuid.uuid4()
    change_id = uuid.uuid4()

    diff_key = f"screenshots/{mon_id}/{run_id}.diff.png"
    storage.put_bytes(key=diff_key, data=_make_png(10, 10, (255, 0, 0)), content_type="image/png")

    monitor = Monitor(
        id=mon_id,
        workspace_id=ws_id,
        name="Visual",
        url="https://example.com",
        mode="visual",
        screenshots_enabled=True,
        next_run_at=datetime.now(UTC),
    )
    prev_snap = Snapshot(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=prev_run_id,
        content_hash="h0",
        normalized_text="ahash:00\nphash:" + ("00" * 32) + "\nsha256:0\nsize:10x10",
    )
    curr_snap = Snapshot(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=run_id,
        content_hash="h1",
        normalized_text="ahash:ff\nphash:" + ("ff" * 32) + "\nsha256:1\nsize:10x10",
    )
    change = ChangeEvent(
        id=change_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=run_id,
        previous_snapshot_id=prev_snap.id,
        new_snapshot_id=curr_snap.id,
        previous_hash="h0",
        new_hash="h1",
        diff_summary="Visual changed",
        is_noise=False,
        is_read=False,
        created_at=datetime.now(UTC),
    )

    db = MagicMock()
    db.scalar.return_value = change
    db.get.side_effect = lambda model, pk: (
        prev_snap if pk == prev_snap.id else curr_snap if pk == curr_snap.id else monitor
    )
    with patch(
        "app.routers.monitors.presigned_get_url",
        side_effect=storage.StorageError("local", "no s3"),
    ):
        detail = get_change(workspace_id=ws_id, change_id=change_id, db=db, _workspace=MagicMock())

    assert detail.diff_screenshot_url is not None
    assert f"screenshots/{mon_id}/{run_id}.diff.png" in detail.diff_screenshot_url


def test_retention_deletes_diff_png_alongside_run_png(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(storage, "_use_local", lambda: True)
    monkeypatch.setattr(storage, "_local_root", lambda: tmp_path)

    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    run_id = uuid.uuid4()
    png_key = f"screenshots/{mon_id}/{run_id}.png"
    diff_key = f"screenshots/{mon_id}/{run_id}.diff.png"
    storage.put_bytes(key=png_key, data=b"png", content_type="image/png")
    storage.put_bytes(key=diff_key, data=b"diff", content_type="image/png")

    old_run = MonitorRun(
        id=run_id,
        monitor_id=mon_id,
        workspace_id=ws_id,
        config_version=1,
        idempotency_key="r1",
        scheduled_at=datetime.now(UTC),
        status="succeeded",
        attempt=1,
    )
    fake_db = SimpleNamespace(
        scalars=lambda _s: SimpleNamespace(all=lambda: [old_run]),
        delete=lambda _o: None,
    )
    deleted_count, obj_deleted = retention._delete_runs_orm(
        fake_db,
        run_cutoff=datetime.now(UTC),
        workspace_id=ws_id,
    )
    assert deleted_count == 1
    assert obj_deleted == 2
    assert storage.object_exists(png_key) is False
    assert storage.object_exists(diff_key) is False


def test_migration_026_chain_and_columns() -> None:
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1] / "alembic" / "versions" / "026_monitor_capabilities.py"
    )
    spec = importlib.util.spec_from_file_location("m026", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "026_monitor_capabilities"
    assert mod.down_revision == "025_fk_and_created_at_indexes"
    for col in ("wait_selector", "http_method", "request_headers_ciphertext", "request_body"):
        assert col in Monitor.__table__.columns
