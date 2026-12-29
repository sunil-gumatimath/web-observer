"""Tests for monitor mode fixes (CSS selector scoping, visual parity, RSS display, headers, prices, export)."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.models.entities import ChangeEvent, Monitor, Snapshot
from app.routers import enterprise
from app.routers.monitors_history import get_change, get_snapshot
from app.services import bulk_import, fetcher
from app.services.extract import ExtractionError, extract_price
from app.services.fetcher import FetchResult, fetch_url
from app.services.pipeline import extract_normalized
from app.services.storage import StorageError
from app.services.visual import REGION_MISSING_MARKER


def _fetch(text: str, content_type: str = "text/html") -> FetchResult:
    return FetchResult(
        final_url="https://example.com/",
        status_code=200,
        content=text.encode("utf-8"),
        text=text,
        content_type=content_type,
        latency_ms=5,
    )


def _monitor(mode: str, **kw) -> Monitor:
    return Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="m",
        url="https://example.com/",
        mode=mode,
        **kw,
    )


def test_page_content_css_selector_scopes_markdown_and_applies_ignores() -> None:
    html = """
    <html><body>
      <nav><a href="/">Home</a></nav>
      <main>
        <p>Unwatched intro paragraph that is long enough to trigger main content extraction on its own when unscoped.</p>
        <section id="pricing">
          <h2>Pro Plan</h2>
          <p>$49/mo</p>
          <span class="promo">Limited time banner</span>
        </section>
      </main>
    </body></html>
    """
    mon = _monitor(
        "page_content",
        css_selector="#pricing",
        ignore_selectors=[".promo"],
        ignore_regexes=[r"Pro\s+"],
    )
    text, items = extract_normalized(mon, _fetch(html))
    assert items is None
    assert "Plan" in text
    assert "$49/mo" in text
    assert "Unwatched intro" not in text
    assert "Home" not in text
    assert "Limited time banner" not in text


def test_page_content_css_selector_inside_header_not_stripped_as_boilerplate() -> None:
    html = """
    <html><body>
      <header><div class="announcement">Scheduled maintenance Sunday</div></header>
      <main><p>Normal body copy</p></main>
    </body></html>
    """
    mon = _monitor("page_content", css_selector=".announcement")
    text, _ = extract_normalized(mon, _fetch(html))
    assert "Scheduled maintenance Sunday" in text
    assert "Normal body copy" not in text


def test_page_content_missing_css_selector_raises_selector_not_found() -> None:
    html = "<html><body><main><p>Hello world</p></main></body></html>"
    mon = _monitor("page_content", css_selector=".missing-section")
    with pytest.raises(ExtractionError) as exc:
        extract_normalized(mon, _fetch(html))
    assert exc.value.code == "selector_not_found"


def test_page_content_invalid_css_selector_raises_extraction_failed() -> None:
    html = "<html><body><main><p>Hello world</p></main></body></html>"
    mon = _monitor("page_content", css_selector=":::")
    with pytest.raises(ExtractionError) as exc:
        extract_normalized(mon, _fetch(html))
    assert exc.value.code == "extraction_failed"


def _visual_change_db(
    *,
    monitor: Monitor,
    prev_text: str,
    curr_text: str,
):
    ws_id = monitor.workspace_id
    mon_id = monitor.id
    change_id = uuid.uuid4()
    prev_snap_id = uuid.uuid4()
    curr_snap_id = uuid.uuid4()
    change = ChangeEvent(
        id=change_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=uuid.uuid4(),
        previous_snapshot_id=prev_snap_id,
        new_snapshot_id=curr_snap_id,
        previous_hash="h1",
        new_hash="h2",
        diff_summary="Visual change detected",
        created_at=datetime.now(UTC),
    )
    prev_snap = Snapshot(
        id=prev_snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=uuid.uuid4(),
        content_hash="h1",
        normalized_text=prev_text,
        created_at=datetime.now(UTC),
    )
    curr_snap = Snapshot(
        id=curr_snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=change.run_id,
        content_hash="h2",
        normalized_text=curr_text,
        created_at=datetime.now(UTC),
    )
    db = MagicMock()
    db.scalar.return_value = change

    def mock_get(cls, pk):
        if cls is Snapshot:
            if pk == prev_snap_id:
                return prev_snap
            if pk == curr_snap_id:
                return curr_snap
        if cls is Monitor and pk == mon_id:
            return monitor
        return None

    db.get.side_effect = mock_get
    return ws_id, change_id, db


def test_get_change_visual_respects_min_diff_chars_threshold() -> None:
    mon = _monitor("visual", alert_config={"min_diff_chars": 20})
    ws_id, change_id, db = _visual_change_db(
        monitor=mon,
        prev_text="ahash:0000\nphash:" + "00" * 32,
        curr_text="ahash:0000\nphash:" + "ff" * 32,
    )
    res = get_change(workspace_id=ws_id, change_id=change_id, db=db, _workspace=MagicMock())
    assert res.diff is not None
    assert "threshold:      20" in res.diff


def test_get_change_visual_reports_missing_region_marker() -> None:
    mon = _monitor("visual", css_selector="#hero")
    ws_id, change_id, db = _visual_change_db(
        monitor=mon,
        prev_text="ahash:0123456789abcdef\nphash:00\nsha256:abc\nsize:1280x720",
        curr_text=REGION_MISSING_MARKER,
    )
    res = get_change(workspace_id=ws_id, change_id=change_id, db=db, _workspace=MagicMock())
    assert res.diff is not None
    assert "watched region selector: #hero" in res.diff
    assert "(region missing)" in res.diff
    assert "unreadable" not in res.diff


def test_get_snapshot_and_get_change_strip_rss_identity_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    prev_snap_id = uuid.uuid4()
    change_id = uuid.uuid4()
    raw_prev = "- [First post](https://example.com/1)<!--mtw-id:tag%3A1-->"
    raw_curr = (
        "- [First post](https://example.com/1)<!--mtw-id:tag%3A1-->\n"
        "- [Second post](https://example.com/2)<!--mtw-id:tag%3A2-->"
    )
    mon = _monitor("rss_feed")
    mon.id = mon_id
    mon.workspace_id = ws_id
    prev_snap = Snapshot(
        id=prev_snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=uuid.uuid4(),
        content_hash="h1",
        normalized_text=raw_prev,
        created_at=datetime.now(UTC),
    )
    curr_snap = Snapshot(
        id=snap_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=uuid.uuid4(),
        content_hash="h2",
        normalized_text=raw_curr,
        created_at=datetime.now(UTC),
    )
    change = ChangeEvent(
        id=change_id,
        workspace_id=ws_id,
        monitor_id=mon_id,
        run_id=curr_snap.run_id,
        previous_snapshot_id=prev_snap_id,
        new_snapshot_id=snap_id,
        previous_hash="h1",
        new_hash="h2",
        diff_summary="List changed: +1 added",
        created_at=datetime.now(UTC),
    )

    db = MagicMock()

    def mock_get(cls, pk):
        if cls is Snapshot:
            if pk == prev_snap_id:
                return prev_snap
            if pk == snap_id:
                return curr_snap
        if cls is Monitor and pk == mon_id:
            return mon
        return None

    db.get.side_effect = mock_get
    monkeypatch.setattr("app.routers.monitors_history.get_bytes", lambda _k: None)

    with patch(
        "app.routers.monitors_history.presigned_get_url", side_effect=StorageError("local", "no s3")
    ):
        db.scalar.return_value = curr_snap
        snap_out = get_snapshot(
            workspace_id=ws_id, snapshot_id=snap_id, db=db, _workspace=MagicMock()
        )
    assert "mtw-id" not in snap_out.normalized_text
    assert "[Second post](https://example.com/2)" in snap_out.normalized_text

    db.scalar.return_value = change
    change_out = get_change(workspace_id=ws_id, change_id=change_id, db=db, _workspace=MagicMock())
    assert change_out.diff is not None
    assert "+ [Second post](https://example.com/2)" in change_out.diff
    assert change_out.previous_text is not None and "mtw-id" not in change_out.previous_text
    assert change_out.new_text is not None and "mtw-id" not in change_out.new_text


@pytest.mark.parametrize(
    ("mode", "expected_accept"),
    [
        ("json_field", "application/json"),
        ("rss_feed", "application/rss+xml"),
        ("site_links", "application/xml"),
    ],
)
def test_fetch_url_sends_mode_accept_header(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected_accept: str,
) -> None:
    seen_headers: list[dict[str, str]] = []

    @contextmanager
    def fake_pinned_stream(url: str, *, timeout, headers: dict[str, str]):
        seen_headers.append(dict(headers))
        yield SimpleNamespace(
            is_redirect=False,
            status_code=200,
            headers={"content-type": "text/plain"},
            encoding="utf-8",
            iter_bytes=lambda: iter([b"{}"]),
        )

    monkeypatch.setattr(
        fetcher, "validate_url_for_fetch", lambda u, resolve_dns=True: SimpleNamespace(url=u)
    )
    monkeypatch.setattr(fetcher, "_pinned_stream", fake_pinned_stream)

    fetch_url(
        "https://example.com/endpoint",
        timeout_seconds=10,
        max_response_bytes=10_000,
        mode=mode,
    )
    assert len(seen_headers) == 1
    assert expected_accept in seen_headers[0].get("Accept", "")


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("<span>CA$19.99</span>", "CAD 19.99"),
        ("<span>A$29.99</span>", "AUD 29.99"),
        ("<span>AU$29.99</span>", "AUD 29.99"),
        ("<span>NZ$39.99</span>", "NZD 39.99"),
        ("<span>HK$120</span>", "HKD 120"),
        ("<span>S$45.00</span>", "SGD 45.00"),
        ("<span>R$99,90</span>", "BRL 99.90"),
        ("<span>MX$299.00</span>", "MXN 299.00"),
        ("<span>NT$500</span>", "TWD 500"),
        ("<span>US$19.99</span>", "USD 19.99"),
        ("<span>CN¥100</span>", "CNY 100"),
        ("<span>$19.99</span>", "USD 19.99"),
        ("<span>1.200 ¥</span>", "JPY 1200"),
    ],
)
def test_extract_price_disambiguates_prefixed_currency_symbols(
    snippet: str,
    expected: str,
) -> None:
    assert extract_price(f"<html><body>{snippet}</body></html>") == expected


def test_export_monitors_json_and_csv_roundtrip_through_bulk_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_id = uuid.uuid4()
    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        name="Pricing Watch",
        url="https://example.com/pricing",
        mode="page_content",
        css_selector="#pricing",
        schedule_interval_minutes=120,
        timezone="America/New_York",
        enabled=True,
        js_required=True,
        screenshots_enabled=True,
        watch_note="Track plan prices",
        semantic_trigger="Alert on price hike",
        tags=["pricing", "tier-1"],
        ignore_selectors=[".cookie"],
        ignore_regexes=[r"Updated \d+"],
        alert_config={"min_diff_chars": 25},
    )

    class _ExportDB:
        def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: [mon])

        def add(self, _obj):
            return None

        def commit(self):
            return None

    monkeypatch.setattr(enterprise, "write_audit", lambda *a, **k: None)
    principal = SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com")
    ws = SimpleNamespace(id=ws_id, plan="pro")

    json_resp = enterprise.export_monitors(
        ws_id,
        _ExportDB(),  # type: ignore[arg-type]
        principal,  # type: ignore[arg-type]
        ws,  # type: ignore[arg-type]
        format="json",
    )
    exported_json = json.loads(json_resp.body.decode("utf-8"))
    assert len(exported_json) == 1
    assert exported_json[0]["tags"] == ["pricing", "tier-1"]
    assert exported_json[0]["ignore_selectors"] == [".cookie"]
    assert exported_json[0]["ignore_regexes"] == [r"Updated \d+"]
    assert exported_json[0]["alert_config"] == {"min_diff_chars": 25}
    assert exported_json[0]["screenshots_enabled"] is True
    assert exported_json[0]["timezone"] == "America/New_York"

    csv_resp = enterprise.export_monitors(
        ws_id,
        _ExportDB(),  # type: ignore[arg-type]
        principal,  # type: ignore[arg-type]
        ws,  # type: ignore[arg-type]
        format="csv",
    )
    csv_rows = bulk_import.parse_csv(csv_resp.body.decode("utf-8"))
    assert len(csv_rows) == 1

    monkeypatch.setattr(
        bulk_import, "get_plan", lambda _w: SimpleNamespace(name="pro", min_interval_minutes=5)
    )
    monkeypatch.setattr(bulk_import, "validate_url_for_fetch", lambda *a, **k: None)
    monkeypatch.setattr(bulk_import, "assert_can_create_monitor", lambda *a, **k: None)

    for rows in (exported_json, csv_rows):
        added: list[object] = []

        class _ImportDB:
            def __init__(self, store: list[object]) -> None:
                self._store = store

            def scalars(self, _stmt):
                return SimpleNamespace(all=lambda: [])

            def add(self, obj):
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                self._store.append(obj)

            def flush(self):
                return None

        res = bulk_import.import_monitors(
            _ImportDB(added),  # type: ignore[arg-type]
            ws,  # type: ignore[arg-type]
            rows,
        )
        assert res.errors == []
        assert len(res.created) == 1
        imported_mon = next(o for o in added if isinstance(o, Monitor))
        assert imported_mon.css_selector == "#pricing"
        assert imported_mon.timezone == "America/New_York"
        assert imported_mon.screenshots_enabled is True
        assert imported_mon.watch_note == "Track plan prices"
        assert imported_mon.semantic_trigger == "Alert on price hike"
        assert imported_mon.tags == ["pricing", "tier-1"]
        assert imported_mon.ignore_selectors == [".cookie"]
        assert imported_mon.ignore_regexes == [r"Updated \d+"]
        assert imported_mon.alert_config == {"min_diff_chars": 25}
