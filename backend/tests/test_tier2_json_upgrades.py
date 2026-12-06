"""TDD tests for Tier 2.2: JSONPath wildcards, POST bodies, and encrypted custom headers."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.models.entities import Monitor
from app.schemas import MonitorCreate, MonitorOut, MonitorUpdate
from app.services import fetcher
from app.services.extract import ExtractionError
from app.services.fetcher import FetchResult, fetch_url
from app.services.pipeline import extract_normalized
from app.services.structured import extract_json_field, resolve_json_path

# ---------------------------------------------------------------------------
# 1) Wildcard [*] projection in resolve_json_path / extract_json_field
# ---------------------------------------------------------------------------


def test_resolve_json_path_wildcard_projection_and_nested_wildcards() -> None:
    payload = {
        "items": [{"id": 1, "price": 10}, {"id": 2, "price": 25}],
        "groups": [
            {"members": [{"name": "Alice"}, {"name": "Bob"}]},
            {"members": [{"name": "Carol"}]},
        ],
        "empty": [],
    }
    assert resolve_json_path(payload, "$.items[*].price") == [10, 25]
    assert extract_json_field(json.dumps(payload), "$.items[*].price") == "[10,25]"
    assert resolve_json_path(payload, "$.groups[*].members[*].name") == [
        "Alice",
        "Bob",
        "Carol",
    ]
    assert resolve_json_path(payload, "$.empty[*].price") == []

    with pytest.raises(ExtractionError) as exc:
        resolve_json_path({"items": {"price": 10}}, "$.items[*].price")
    assert exc.value.code == "selector_not_found"


def test_pipeline_json_field_supports_wildcard_path() -> None:
    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Status API",
        url="https://api.example/statuses",
        mode="json_field",
        css_selector="$.services[*].status",
        next_run_at=datetime.now(UTC),
    )
    body = json.dumps({"services": [{"status": "up"}, {"status": "degraded"}]})
    res = FetchResult(
        final_url=mon.url,
        status_code=200,
        content=body.encode(),
        text=body,
        content_type="application/json",
        latency_ms=8,
    )
    normalized, items = extract_normalized(mon, res)
    assert items is None
    assert normalized == '["up","degraded"]'


# ---------------------------------------------------------------------------
# 2) Schema validation for http_method, request_headers, request_body
# ---------------------------------------------------------------------------


def test_schema_validates_http_method_headers_and_body() -> None:
    mc = MonitorCreate(
        name="GraphQL API",
        url="https://api.example/graphql",
        mode="json_field",
        css_selector="$.data.status",
        http_method="post",
        request_headers={"Authorization": "Bearer top-secret", "X-Env": "prod"},
        request_body='{"query":"{ status }"}',
    )
    assert mc.http_method == "POST"
    assert mc.request_headers == {"Authorization": "Bearer top-secret", "X-Env": "prod"}

    # CRLF header injection rejected
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Bad header",
            url="https://api.example/v1",
            mode="json_field",
            css_selector="$.ok",
            request_headers={"Authorization": "Bearer x\r\nInjected: yes"},
        )

    # Protected transport header Host rejected
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="Host header",
            url="https://api.example/v1",
            mode="json_field",
            css_selector="$.ok",
            request_headers={"Host": "evil.example"},
        )

    # POST rejected for JS / visual monitors
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="JS POST",
            url="https://example.com",
            mode="page_content",
            js_required=True,
            http_method="POST",
        )

    # Body on GET rejected
    with pytest.raises(ValidationError):
        MonitorCreate(
            name="GET with body",
            url="https://api.example/v1",
            mode="json_field",
            css_selector="$.ok",
            http_method="GET",
            request_body="hello",
        )

    upd = MonitorUpdate(http_method="POST", request_headers={})
    assert upd.http_method == "POST"
    assert upd.request_headers == {}


def test_request_headers_encrypted_at_rest_and_redacted_in_monitor_out() -> None:
    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Private API",
        url="https://api.example/private",
        mode="json_field",
        css_selector="$.value",
        schedule_interval_minutes=60,
        timezone="UTC",
        next_run_at=datetime.now(UTC),
        enabled=True,
        config_version=1,
        timeout_seconds=30,
        js_required=False,
        consecutive_failures=0,
        screenshots_enabled=False,
        created_at=datetime.now(UTC),
    )
    mon.set_request_headers({"X-Env": "prod", "Authorization": "Bearer ultra-secret-token"})
    assert mon.request_headers_ciphertext is not None
    assert mon.request_headers_ciphertext.startswith("enc:v2:")
    assert "ultra-secret-token" not in mon.request_headers_ciphertext
    assert mon.get_request_headers() == {
        "X-Env": "prod",
        "Authorization": "Bearer ultra-secret-token",
    }

    out = MonitorOut.model_validate(mon)
    dumped = json.dumps(out.model_dump(mode="json"))
    assert "ultra-secret-token" not in dumped
    assert out.configured_header_names == ["Authorization", "X-Env"]


# ---------------------------------------------------------------------------
# 3) Fetcher POST + custom headers + cross-origin header stripping + worker
# ---------------------------------------------------------------------------


def test_fetch_url_post_headers_and_cross_origin_redirect_strips_secrets(monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    responses = [
        SimpleNamespace(
            is_redirect=True,
            status_code=302,
            headers={"location": "https://cdn.other.example/public"},
            encoding="utf-8",
            iter_bytes=lambda: iter([]),
        ),
        SimpleNamespace(
            is_redirect=False,
            status_code=200,
            headers={"content-type": "application/json"},
            encoding="utf-8",
            iter_bytes=lambda: iter([b'{"ok":true}']),
        ),
    ]

    @contextmanager
    def fake_pinned_stream(url: str, *, timeout, headers: dict[str, str], **kwargs):
        calls.append({"url": url, "headers": dict(headers), **kwargs})
        yield responses.pop(0)

    monkeypatch.setattr(
        fetcher, "validate_url_for_fetch", lambda u, resolve_dns=True: SimpleNamespace(url=u)
    )
    monkeypatch.setattr(fetcher, "_pinned_stream", fake_pinned_stream)

    res = fetch_url(
        "https://api.example/graphql",
        timeout_seconds=10,
        max_response_bytes=10_000,
        mode="json_field",
        http_method="POST",
        request_headers={"Authorization": "Bearer secret-key", "X-Trace": "1"},
        request_body='{"query":"{ ok }"}',
    )
    assert res.status_code == 200
    assert len(calls) == 2

    # First hop: POST + secret header + auto Content-Type + body
    assert calls[0]["method"] == "POST"
    assert calls[0]["content"] == '{"query":"{ ok }"}'
    assert calls[0]["headers"]["Authorization"] == "Bearer secret-key"
    assert calls[0]["headers"]["Content-Type"] == "application/json"

    # Cross-origin 302 redirect: secrets stripped & method downgraded to GET
    assert calls[1].get("method", "GET") == "GET"
    assert calls[1].get("content") is None
    assert "Authorization" not in calls[1]["headers"]
    assert "X-Trace" not in calls[1]["headers"]


def test_http_worker_forwards_decrypted_headers_method_and_body(monkeypatch) -> None:
    import app.workers.checks as checks

    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="API POST",
        url="https://api.example/v1/query",
        mode="json_field",
        css_selector="$.ok",
        http_method="POST",
        request_body='{"hello":1}',
        timeout_seconds=15,
        max_response_bytes=100_000,
        js_required=False,
        next_run_at=datetime.now(UTC),
    )
    mon.set_request_headers({"X-API-Key": "secret-api-key"})

    seen: dict[str, object] = {}

    def _fake_fetch(url: str, **kwargs: object) -> FetchResult:
        seen["url"] = url
        seen.update(kwargs)
        return FetchResult(
            final_url=url,
            status_code=200,
            content=b'{"ok":true}',
            text='{"ok":true}',
            content_type="application/json",
            latency_ms=5,
        )

    def _fake_execute(run_id, fetch_fn, *, pre_run_hook=None, worker_label=""):
        fetch_fn(mon, SimpleNamespace())
        return SimpleNamespace(status="succeeded")

    monkeypatch.setattr(checks, "fetch_url", _fake_fetch)
    monkeypatch.setattr(checks, "execute_monitored_run", _fake_execute)

    checks.run_http_check.fn("run-json-1")
    assert seen["http_method"] == "POST"
    assert seen["request_body"] == '{"hello":1}'
    assert seen["request_headers"] == {"X-API-Key": "secret-api-key"}


def test_export_monitors_includes_method_and_body_but_never_raw_headers(monkeypatch) -> None:
    from app.routers import enterprise

    ws_id = uuid.uuid4()
    mon = Monitor(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        name="GraphQL",
        url="https://api.example/graphql",
        mode="json_field",
        css_selector="$.data.ok",
        http_method="POST",
        request_body='{"query":"{ ok }"}',
        schedule_interval_minutes=60,
        timezone="UTC",
        enabled=True,
        js_required=False,
        screenshots_enabled=False,
    )
    mon.set_request_headers({"Authorization": "Bearer do-not-leak-me"})

    fake_db = SimpleNamespace(
        scalars=lambda _s: SimpleNamespace(all=lambda: [mon]),
        add=lambda _o: None,
        commit=lambda: None,
    )
    monkeypatch.setattr(enterprise, "write_audit", lambda *a, **k: None)
    principal = SimpleNamespace(user_id=uuid.uuid4(), email="a@b.com")
    ws = SimpleNamespace(id=ws_id, plan="pro")

    resp = enterprise.export_monitors(ws_id, fake_db, principal, ws, format="json")
    raw = resp.body.decode("utf-8")
    assert "do-not-leak-me" not in raw
    parsed = json.loads(raw)
    assert parsed[0]["http_method"] == "POST"
    assert parsed[0]["request_body"] == '{"query":"{ ok }"}'
