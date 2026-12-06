"""TDD tests for Tier 1 features: wait_selector exposure and JS selector-preview."""

from __future__ import annotations

import io
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.models.entities import Monitor
from app.routers.monitors import SelectorPreviewIn
from app.schemas import MonitorCreate, MonitorOut, MonitorUpdate
from app.services.bulk_import import import_monitors
from app.services.fetcher import FetchResult
from app.services.selector_preview import fetch_selector_preview


def _make_request(path: str = "/api/v1/test") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
        "server": ("testserver", 80),
        "query_string": b"",
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# Tier 1.1: wait_selector schema, ORM, worker, and export/import
# ---------------------------------------------------------------------------


def test_wait_selector_schema_trim_and_validation() -> None:
    created = MonitorCreate(
        name="SPA Monitor",
        url="https://example.com/app",
        mode="page_content",
        js_required=True,
        wait_selector="  .price-ready  ",
    )
    assert created.wait_selector == ".price-ready"

    blank = MonitorCreate(
        name="SPA Monitor",
        url="https://example.com/app",
        mode="page_content",
        wait_selector="   ",
    )
    assert blank.wait_selector is None

    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Too long",
            url="https://example.com/app",
            mode="page_content",
            wait_selector="a" * 301,
        )

    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Bad chars",
            url="https://example.com/app",
            mode="page_content",
            wait_selector=".a\n.b",
        )

    upd = MonitorUpdate(wait_selector="  [data-loaded='1'] ")
    assert upd.wait_selector == "[data-loaded='1']"


def test_wait_selector_on_monitor_orm_and_out() -> None:
    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="SPA",
        url="https://example.com",
        mode="page_content",
        schedule_interval_minutes=60,
        timezone="UTC",
        next_run_at=datetime.now(UTC),
        enabled=True,
        config_version=1,
        timeout_seconds=30,
        js_required=False,
        consecutive_failures=0,
        screenshots_enabled=False,
        wait_selector=".hydrated",
        created_at=datetime.now(UTC),
    )
    out = MonitorOut.model_validate(mon)
    assert out.wait_selector == ".hydrated"


def test_browser_check_forwards_wait_selector_for_page_content(monkeypatch) -> None:
    import app.workers.browser_checks as bc

    monitor = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        url="https://example.com/app",
        mode="page_content",
        js_required=True,
        css_selector=None,
        wait_selector=".loaded-widget",
        ignore_selectors=None,
        timeout_seconds=30,
        max_response_bytes=2_000_000,
    )
    run = SimpleNamespace(id=uuid.uuid4(), status="queued")
    captured: dict[str, object] = {}

    def _fake_browser(url: str, **kwargs: object) -> FetchResult:
        captured["url"] = url
        captured.update(kwargs)
        return FetchResult(
            final_url=url,
            status_code=200,
            content=b"<html><body><main><p>Hydrated hello world content</p></main></body></html>",
            text="<html><body><main><p>Hydrated hello world content</p></main></body></html>",
            content_type="text/html; charset=utf-8",
            latency_ms=25,
        )

    def _fake_execute(run_id, fetch_fn, *, pre_run_hook=None, worker_label=""):
        assert fetch_fn(monitor, run).status_code == 200
        return SimpleNamespace(status="succeeded", change_id=None)

    monkeypatch.setattr(bc, "fetch_url_browser", _fake_browser)
    monkeypatch.setattr(bc, "execute_monitored_run", _fake_execute)

    bc.run_browser_check.fn(str(run.id))
    assert captured["wait_selector"] == ".loaded-widget"


def test_browser_check_forwards_wait_selector_for_visual(monkeypatch) -> None:
    import app.workers.browser_checks as bc

    monitor = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        url="https://example.com/dash",
        mode="visual",
        js_required=True,
        css_selector="#dash",
        wait_selector=".chart-ready",
        ignore_selectors=None,
        timeout_seconds=30,
        max_response_bytes=2_000_000,
    )
    run = SimpleNamespace(id=uuid.uuid4(), status="queued")
    captured: dict[str, object] = {}

    def _fake_capture(url: str, **kwargs: object):
        captured["url"] = url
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
    assert captured["wait_selector"] == ".chart-ready"


def test_visual_capture_and_cli_support_wait_selector(monkeypatch) -> None:
    from app.services import playwright_job, visual

    seen_cmd: list[str] = []

    def _fake_run(cmd, **kwargs):
        seen_cmd.extend(cmd)
        out_idx = cmd.index("--out") + 1
        meta_idx = cmd.index("--meta") + 1
        # 1x1 PNG
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
        with open(cmd[out_idx], "wb") as f:
            f.write(buf.getvalue())
        with open(cmd[meta_idx], "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ok": True,
                    "ahash": "00" * 8,
                    "phash": "00" * 32,
                    "sha256": "aa",
                    "width": 8,
                    "height": 8,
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

    visual.capture_screenshot("https://example.com", wait_selector=".chart-ready")
    assert "--wait-selector" in seen_cmd
    assert seen_cmd[seen_cmd.index("--wait-selector") + 1] == ".chart-ready"

    # Also verify CLI subparser accepts --wait-selector on `screenshot`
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
    import tempfile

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
                "--wait-selector",
                ".chart-ready",
            ]
        )
    assert rc == 0
    assert called["wait_selector"] == ".chart-ready"


def test_bulk_import_and_export_wait_selector(monkeypatch) -> None:
    from app.routers import enterprise
    from app.services import bulk_import

    ws = SimpleNamespace(id=uuid.uuid4(), plan="pro")
    monkeypatch.setattr(
        bulk_import, "get_plan", lambda _w: SimpleNamespace(name="pro", min_interval_minutes=5)
    )
    monkeypatch.setattr(bulk_import, "validate_url_for_fetch", lambda *a, **k: None)
    monkeypatch.setattr(bulk_import, "assert_can_create_monitor", lambda *a, **k: None)
    monkeypatch.setattr(enterprise, "write_audit", lambda *a, **k: None)

    class _DB:
        def __init__(self) -> None:
            self.created: list[Monitor] = []

        def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: [])

        def scalar(self, _stmt):
            return 0

        def add(self, obj: object) -> None:
            if isinstance(obj, Monitor):
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                self.created.append(obj)

        def flush(self) -> None:
            return None

        def commit(self) -> None:
            return None

    db = _DB()
    res = import_monitors(
        db,
        ws,
        [
            {
                "name": "Wait test",
                "url": "https://example.com/spa",
                "mode": "page_content",
                "js_required": True,
                "wait_selector": ".ready",
            }
        ],
    )
    assert len(res.created) == 1
    assert db.created[0].wait_selector == ".ready"

    # Overlong wait_selector rejected
    res_bad = import_monitors(
        db,
        ws,
        [{"name": "Bad", "url": "https://example.com/2", "wait_selector": "x" * 301}],
    )
    assert len(res_bad.errors) == 1

    # Export JSON includes wait_selector
    fake_db = SimpleNamespace(
        scalars=lambda _s: SimpleNamespace(all=lambda: db.created),
        add=lambda _o: None,
        commit=lambda: None,
    )
    principal = SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com")
    resp = enterprise.export_monitors(ws.id, fake_db, principal, ws, format="json")
    exported = json.loads(resp.body.decode())
    assert exported[0]["wait_selector"] == ".ready"


# ---------------------------------------------------------------------------
# Tier 1.3: Plain-text / raw file support in page_content
# ---------------------------------------------------------------------------


def test_page_content_preserves_robots_llms_and_plain_text_verbatim() -> None:
    from app.services.pipeline import extract_normalized

    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="robots.txt",
        url="https://example.com/robots.txt",
        mode="page_content",
        next_run_at=datetime.now(UTC),
    )
    robots = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /private/\n\n"
        "# Rule with literal <token> and indentation:\n"
        "  key: value # keep indent\n"
        "Sitemap: https://example.com/sitemap.xml\n"
    )
    res = FetchResult(
        final_url="https://example.com/robots.txt",
        status_code=200,
        content=robots.encode(),
        text=robots,
        content_type="text/plain; charset=utf-8",
        latency_ms=10,
    )
    normalized, items = extract_normalized(mon, res)
    assert items is None
    assert "User-agent: *" in normalized
    assert "Disallow: /private/" in normalized
    # Literal angle brackets and YAML/code indentation must not be mangled by HTMLParser/markdownify
    assert "<token>" in normalized
    assert "  key: value # keep indent" in normalized


def test_page_content_plain_text_applies_ignore_regexes_and_handles_csv_yaml() -> None:
    from app.services.pipeline import extract_normalized

    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="llms.txt",
        url="https://example.com/llms.txt",
        mode="page_content",
        ignore_regexes=[r"^# Generated at: .*$"],
        next_run_at=datetime.now(UTC),
    )
    llms = (
        "# Example Docs\n"
        "> Summary of docs\n\n"
        "- [API](/api.md): REST docs\n"
        "# Generated at: 2026-12-07T00:00:00Z\n"
    )
    for ctype in ("text/markdown; charset=utf-8", "text/csv", "application/yaml"):
        res = FetchResult(
            final_url="https://example.com/llms.txt",
            status_code=200,
            content=llms.encode(),
            text=llms,
            content_type=ctype,
            latency_ms=5,
        )
        normalized, _ = extract_normalized(mon, res)
        assert "- [API](/api.md): REST docs" in normalized
        assert "Generated at:" not in normalized


def test_page_content_plain_text_empty_raises_extraction_failed() -> None:
    from app.services.extract import ExtractionError
    from app.services.pipeline import extract_normalized

    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Empty txt",
        url="https://example.com/empty.txt",
        mode="page_content",
        next_run_at=datetime.now(UTC),
    )
    res = FetchResult(
        final_url="https://example.com/empty.txt",
        status_code=200,
        content=b"   \n\n  ",
        text="   \n\n  ",
        content_type="text/plain",
        latency_ms=5,
    )
    with pytest.raises(ExtractionError) as exc:
        extract_normalized(mon, res)
    assert exc.value.code == "extraction_failed"


# ---------------------------------------------------------------------------
# Tier 1.2: JS-rendered selector-preview
# ---------------------------------------------------------------------------


def test_selector_preview_js_required_uses_browser_fetch(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def _boom_http(*args, **kwargs):
        raise AssertionError("plain fetch_url must not be called when js_required=True")

    def _fake_browser(url: str, **kwargs: object) -> FetchResult:
        seen["url"] = url
        seen.update(kwargs)
        return FetchResult(
            final_url="https://example.com/spa",
            status_code=200,
            content=b"",
            text="<html><body><div class='price'>$29</div><script>evil()</script></body></html>",
            content_type="text/html; charset=utf-8",
            latency_ms=42,
        )

    monkeypatch.setattr("app.services.selector_preview.fetch_url", _boom_http)
    monkeypatch.setattr("app.services.selector_preview.fetch_url_browser", _fake_browser)

    preview = fetch_selector_preview("https://example.com/spa", js_required=True)
    assert seen["url"] == "https://example.com/spa"
    assert '<div class="price">$29</div>' in preview.html
    assert "<script" not in preview.html


def test_selector_preview_endpoint_passes_js_required(monkeypatch) -> None:
    from app.routers.monitors import selector_preview

    body = SelectorPreviewIn(url="https://example.com/spa", js_required=True)
    assert body.js_required is True

    called: dict[str, object] = {}

    def _fake_preview(url: str, *, js_required: bool = False):
        called["url"] = url
        called["js_required"] = js_required
        return SimpleNamespace(final_url=url, html="<div>ok</div>", truncated=False)

    monkeypatch.setattr("app.routers.monitors.fetch_selector_preview", _fake_preview)
    ws_id = uuid.uuid4()
    out = selector_preview(
        workspace_id=ws_id,
        body=body,
        request=_make_request(),
        db=SimpleNamespace(),
        _workspace=SimpleNamespace(id=ws_id),
    )
    assert called == {"url": "https://example.com/spa", "js_required": True}
    assert out.html == "<div>ok</div>"
