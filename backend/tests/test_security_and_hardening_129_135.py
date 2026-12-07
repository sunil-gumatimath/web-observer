"""Regression tests for security and hardening issues #129-#134."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.auth import AuthPrincipal
from app.config import Settings, get_settings
from app.rate_limit import limiter
from app.routers import enterprise, monitors, notifications, sharing, workspaces
from app.schemas import _validate_regex_patterns
from app.security.ssrf import (
    PinnedIPTransport,
    SSRFError,
    chromium_sandbox_enabled,
    validate_ip_address,
    validate_url_for_fetch,
)
from app.services import browser_fetch as bf
from app.services.domain_guard import domain_from_url
from app.services.extract import ExtractionError, apply_ignore_regexes


def _req(method: str = "POST", path: str = "/") -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "client": ("127.0.0.1", 12345),
        }
    )


# ---------------------------------------------------------------------------
# #129: ReDoS protection on ignore_regexes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    [
        r"(a+)+b",
        r"(x+)+y",
        r"([a-zA-Z]+)*$",
        r"(a|aa)+b",
    ],
)
def test_validate_regex_patterns_rejects_redos_patterns(pattern: str) -> None:
    with pytest.raises(ValueError, match="unsafe regex"):
        _validate_regex_patterns([pattern])


def test_validate_regex_patterns_allows_safe_patterns() -> None:
    patterns = [r"Updated at \d{4}-\d{2}-\d{2}", r"^\s*Advertisement\s*$", r"(?:foo|bar)+"]
    assert _validate_regex_patterns(patterns) == patterns


def test_apply_ignore_regexes_times_out_on_catastrophic_pattern(monkeypatch) -> None:
    from app.services import extract

    monkeypatch.setattr(extract, "_IGNORE_REGEX_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(ExtractionError, match="timed out"):
        apply_ignore_regexes("a" * 100 + "c", [r"(a|aa)+b"])


# ---------------------------------------------------------------------------
# #130: Rate limits + SSE concurrent stream cap
# ---------------------------------------------------------------------------


def test_expensive_routes_have_explicit_rate_limits() -> None:
    # Ensure route callables are registered in slowapi's explicit route limits.
    limited = {k for k in limiter._route_limits}
    assert f"{monitors.__name__}.discover_sitemap" in limited
    assert f"{monitors.__name__}.create_from_sitemap" in limited
    assert f"{monitors.__name__}.monitor_events" in limited
    assert f"{enterprise.__name__}.bulk_import_monitors" in limited
    assert f"{sharing.__name__}.redeem_invite" in limited


def test_sse_concurrent_stream_cap_returns_429_when_exhausted(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    key = "user:sse-cap-test"
    monitors._sse_active_streams.pop(key, None)

    monkeypatch.setattr(monitors, "_get_monitor", lambda db, w, m: SimpleNamespace(id=m))
    monkeypatch.setattr(monitors, "_key_func", lambda req: key)

    class _DB:
        def rollback(self):
            pass

        def close(self):
            pass

    responses = []
    try:
        for _ in range(monitors.SSE_MAX_CONCURRENT_STREAMS):
            resp = monitors.monitor_events(
                _req("GET", "/events"),
                ws_id,
                mon_id,
                _DB(),  # type: ignore[arg-type]
                SimpleNamespace(id=ws_id),  # type: ignore[arg-type]
            )
            responses.append(resp)

        with pytest.raises(HTTPException) as exc:
            monitors.monitor_events(
                _req("GET", "/events"),
                ws_id,
                mon_id,
                _DB(),  # type: ignore[arg-type]
                SimpleNamespace(id=ws_id),  # type: ignore[arg-type]
            )
        assert exc.value.status_code == 429
    finally:
        monitors._sse_active_streams.pop(key, None)


@pytest.mark.asyncio
async def test_sse_slot_released_if_stream_never_iterated_or_waiter_fails(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    mon_id = uuid.uuid4()
    key = "user:sse-release-test"
    monitors._sse_active_streams.pop(key, None)

    monkeypatch.setattr(monitors, "_get_monitor", lambda db, w, m: SimpleNamespace(id=m))
    monkeypatch.setattr(monitors, "_key_func", lambda req: key)

    class _DB:
        def rollback(self):
            pass

        def close(self):
            pass

    try:
        # 1) Response returned, BackgroundTask runs without iterating body_iterator.
        resp = monitors.monitor_events(
            _req("GET", "/events"),
            ws_id,
            mon_id,
            _DB(),  # type: ignore[arg-type]
            SimpleNamespace(id=ws_id),  # type: ignore[arg-type]
        )
        assert monitors._sse_active_streams.get(key) == 1
        assert resp.background is not None
        await resp.background()
        assert monitors._sse_active_streams.get(key, 0) == 0

        # 2) Waiter construction fails -> slot still released once, and background task is idempotent.
        import app.services.live_events as live_events

        def _boom_waiter(mid):
            raise RuntimeError("redis down")

        monkeypatch.setattr(live_events, "MonitorEventWaiter", _boom_waiter)
        resp2 = monitors.monitor_events(
            _req("GET", "/events"),
            ws_id,
            mon_id,
            _DB(),  # type: ignore[arg-type]
            SimpleNamespace(id=ws_id),  # type: ignore[arg-type]
        )
        assert monitors._sse_active_streams.get(key) == 1
        chunks = [chunk async for chunk in resp2.body_iterator]
        assert any("stream error" in str(c) for c in chunks)
        assert monitors._sse_active_streams.get(key, 0) == 0
        await resp2.background()
        assert monitors._sse_active_streams.get(key, 0) == 0
    finally:
        monitors._sse_active_streams.pop(key, None)


# ---------------------------------------------------------------------------
# #131: Non-root Dockerfile + sandboxed Chromium by default
# ---------------------------------------------------------------------------


def test_dockerfile_sets_non_root_user_and_supervisord_uses_tmp_pid() -> None:
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    supervisord = (root / "docker" / "supervisord.conf").read_text(encoding="utf-8")
    assert "\nUSER app\n" in dockerfile
    assert "PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers" in dockerfile
    assert "pidfile=/tmp/supervisord.pid" in supervisord


def test_chromium_sandbox_enabled_by_default_and_opt_in_disabled(monkeypatch) -> None:
    monkeypatch.delenv("WEB_OBSERVER_CHROMIUM_NO_SANDBOX", raising=False)
    assert chromium_sandbox_enabled() is True
    monkeypatch.setenv("WEB_OBSERVER_CHROMIUM_NO_SANDBOX", "true")
    assert chromium_sandbox_enabled() is False


def test_browser_launch_passes_chromium_sandbox_kwarg(monkeypatch) -> None:
    import sys
    from types import ModuleType

    captured: list[dict[str, object]] = []

    class _Browser:
        def new_context(self, **kw):
            raise RuntimeError("stop after launch")

        def close(self):
            pass

    class _Chromium:
        def launch(self, **kw):
            captured.append(kw)
            return _Browser()

    class _PW:
        chromium = _Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    fake_sync_api = ModuleType("playwright.sync_api")
    fake_sync_api.TimeoutError = TimeoutError  # type: ignore[attr-defined]
    fake_sync_api.sync_playwright = lambda: _PW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)
    monkeypatch.setattr(
        bf,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )
    monkeypatch.delenv("WEB_OBSERVER_CHROMIUM_NO_SANDBOX", raising=False)

    with pytest.raises(bf.FetchError):
        bf._fetch_url_browser_inline(
            "https://example.com", timeout_seconds=10, max_response_bytes=1024
        )
    assert captured[0]["chromium_sandbox"] is True


def test_browser_and_visual_surface_clear_error_when_chromium_sandbox_fails(monkeypatch) -> None:
    import sys
    from types import ModuleType

    from app.services import visual

    class _Chromium:
        def launch(self, **kw):
            raise RuntimeError(
                "BrowserType.launch: Target page, context or browser has been closed\n"
                "FATAL:zygote_host_impl_linux.cc(127)] No usable sandbox! "
                "Update your kernel or see https://chromium.googlesource.com/chromium/src/+/main/docs/linux/suid_sandbox_development.md"
            )

    class _PW:
        chromium = _Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    fake_sync_api = ModuleType("playwright.sync_api")
    fake_sync_api.TimeoutError = TimeoutError  # type: ignore[attr-defined]
    fake_sync_api.sync_playwright = lambda: _PW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)
    monkeypatch.setattr(
        bf,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )
    monkeypatch.setattr(
        visual,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )
    monkeypatch.delenv("WEB_OBSERVER_CHROMIUM_NO_SANDBOX", raising=False)

    with pytest.raises(bf.FetchError) as bf_exc:
        bf._fetch_url_browser_inline(
            "https://example.com", timeout_seconds=10, max_response_bytes=1024
        )
    assert bf_exc.value.code == "internal_error"
    assert "WEB_OBSERVER_CHROMIUM_NO_SANDBOX" in str(bf_exc.value)

    with pytest.raises(visual.FetchError) as vis_exc:
        visual._capture_screenshot_inline("https://example.com", timeout_seconds=10)
    assert vis_exc.value.code == "internal_error"
    assert "WEB_OBSERVER_CHROMIUM_NO_SANDBOX" in str(vis_exc.value)


def test_browser_launch_does_not_misclassify_no_sandbox_flag_when_sandbox_disabled(
    monkeypatch,
) -> None:
    import sys
    from types import ModuleType

    class _Chromium:
        def launch(self, **kw):
            raise RuntimeError(
                "BrowserType.launch: Target page, context or browser has been closed\n"
                "args: [--no-sandbox, --headless]\n"
                "error while loading shared libraries: libnss3.so: cannot open shared object file"
            )

    class _PW:
        chromium = _Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    fake_sync_api = ModuleType("playwright.sync_api")
    fake_sync_api.TimeoutError = TimeoutError  # type: ignore[attr-defined]
    fake_sync_api.sync_playwright = lambda: _PW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)
    monkeypatch.setattr(
        bf,
        "validate_url_for_fetch",
        lambda url, resolve_dns=True: SimpleNamespace(
            url=url, hostname="example.com", resolved_ips=["93.184.216.34"]
        ),
    )
    monkeypatch.setenv("WEB_OBSERVER_CHROMIUM_NO_SANDBOX", "true")

    with pytest.raises(bf.FetchError) as exc:
        bf._fetch_url_browser_inline(
            "https://example.com", timeout_seconds=10, max_response_bytes=1024
        )
    assert "libnss3.so" in str(exc.value)
    assert "WEB_OBSERVER_CHROMIUM_NO_SANDBOX" not in str(exc.value)


# ---------------------------------------------------------------------------
# #133: IPv6 special-purpose ranges + PinnedIPTransport IPv6 bracketing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "addr",
    [
        "::1",
        "::1.2.3.4",
        "::ffff:127.0.0.1",
        "64:ff9b::1",
        "64:ff9b:1::1",
        "100::1",
        "2001:db8::1",
        "fc00::1",
        "fe80::1",
    ],
)
def test_ipv6_special_purpose_addresses_blocked(addr: str) -> None:
    with pytest.raises(SSRFError):
        validate_ip_address(addr)
    with pytest.raises(SSRFError):
        validate_url_for_fetch(f"http://[{addr}]/", resolve_dns=False)


def test_pinned_ip_transport_brackets_ipv6(monkeypatch) -> None:
    observed: dict[str, object] = {}

    def fake_super_handle(self, request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["host_header"] = request.headers.get("Host")
        return httpx.Response(200)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_super_handle)
    transport = PinnedIPTransport(
        pinned_ip="2001:4860:4860::8888",
        server_hostname="example.com",
        verify=False,
    )
    req = httpx.Request("GET", "https://example.com:8443/path")
    resp = transport.handle_request(req)
    assert resp.status_code == 200
    assert observed["url"] == "https://[2001:4860:4860::8888]:8443/path"
    assert observed["host_header"] == "example.com:8443"
    assert str(req.url) == "https://example.com:8443/path"


# ---------------------------------------------------------------------------
# #134: Backend misc hardening
# ---------------------------------------------------------------------------


def test_notification_test_sanitizes_internal_errors(monkeypatch) -> None:
    import app.workers.notifications as notif_worker
    from app.services import usage

    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    ws = SimpleNamespace(id=ws_id, plan="free")
    channel = SimpleNamespace(
        id=ch_id, workspace_id=ws_id, type="slack", address="https://hooks.slack.com/x"
    )

    class _DB:
        def scalar(self, stmt):
            return channel

    monkeypatch.setattr(usage, "assert_can_use_notifications", lambda db, w: None)

    def _boom(*args, **kwargs):
        raise RuntimeError("secret-internal-host.corp:8443 connection refused")

    monkeypatch.setattr(notif_worker, "_send_slack", _boom)
    res = notifications.test_notification_channel(_req(), ws_id, ch_id, _DB(), ws)  # type: ignore[arg-type]
    assert res["ok"] is False
    assert "secret-internal-host" not in res["detail"]


def test_idempotent_notification_channel_create_writes_audit(monkeypatch) -> None:
    ws_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    existing = SimpleNamespace(
        id=ch_id, workspace_id=ws_id, type="email", address="a@b.com", enabled=False
    )
    audits: list[str] = []

    class _DB:
        def scalar(self, stmt):
            return existing

        def commit(self):
            pass

        def refresh(self, obj):
            pass

    monkeypatch.setattr(
        notifications,
        "write_audit",
        lambda db, **kwargs: audits.append(kwargs["action"]),
    )
    body = notifications.NotificationChannelCreate(type="email", address="a@b.com", enabled=True)
    principal = AuthPrincipal(user=None, is_internal=True)
    notifications.create_notification_channel(
        _req(),
        ws_id,
        body,
        _DB(),  # type: ignore[arg-type]
        principal,
        SimpleNamespace(id=ws_id),  # type: ignore[arg-type]
    )
    assert audits == ["notification_channel.updated"]


def test_workspace_settings_hides_non_catalog_server_llm_base(monkeypatch) -> None:
    ws = SimpleNamespace(
        id=uuid.uuid4(),
        ai_summaries_enabled=True,
        llm_api_key=None,
        llm_api_base=None,
        llm_model=None,
        resend_api_key=None,
        email_from=None,
    )
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: Settings(
            app_env="development",
            ai_summaries_enabled=True,
            llm_api_base="https://internal-llm.corp.local/v1",
            llm_api_key="sk-server",
            llm_model="gpt-4o-mini",
            email_from="no-reply@example.com",
        ),
    )
    out = workspaces.get_workspace_settings(ws.id, SimpleNamespace(), ws)  # type: ignore[arg-type]
    assert out["llm_api_base"] is None


def test_workspace_settings_preserves_catalog_server_llm_base_with_trailing_slash(
    monkeypatch,
) -> None:
    ws = SimpleNamespace(
        id=uuid.uuid4(),
        ai_summaries_enabled=True,
        llm_api_key=None,
        llm_api_base=None,
        llm_model=None,
        resend_api_key=None,
        email_from=None,
    )
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: Settings(
            app_env="development",
            ai_summaries_enabled=True,
            llm_api_base="https://api.kilo.ai/api/gateway/",
            llm_api_key="sk-server",
            llm_model="kilo-auto/free",
            email_from="no-reply@example.com",
        ),
    )
    out = workspaces.get_workspace_settings(ws.id, SimpleNamespace(), ws)  # type: ignore[arg-type]
    assert out["llm_api_base"] == "https://api.kilo.ai/api/gateway"


@pytest.mark.asyncio
async def test_stripe_checkout_ignores_non_sub_prefix_subscription_id(monkeypatch) -> None:
    import hashlib
    import hmac
    import time

    ws_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        plan="free",
        plan_status="active",
        stripe_customer_id="cus_123",
        stripe_subscription_id=None,
    )

    class _DB:
        def get(self, model, pk):
            return ws

        def scalar(self, stmt):
            return ws

        def commit(self):
            pass

    called_fetch = []
    monkeypatch.setattr(
        enterprise,
        "_fetch_stripe_subscription_status",
        lambda sub_id, secret: called_fetch.append(sub_id) or "active",
    )
    wh_secret = "whsec_test_secret"
    monkeypatch.setattr(
        enterprise,
        "get_settings",
        lambda: Settings(
            app_env="development",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret=wh_secret,
        ),
    )
    payload = json.dumps(
        {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "customer": "cus_123",
                    "subscription": "../customers/cus_evil",
                    "metadata": {"workspace_id": str(ws_id), "plan": "pro"},
                }
            },
        }
    ).encode("utf-8")
    ts = int(time.time())
    sig = hmac.new(
        wh_secret.encode("utf-8"),
        f"{ts}.".encode() + payload,
        hashlib.sha256,
    ).hexdigest()
    sig_header = f"t={ts},v1={sig}"
    req = Request(
        {"type": "http", "method": "POST", "path": "/api/v1/billing/webhook", "headers": []},
    )
    req._body = payload  # type: ignore[attr-defined]
    await enterprise.stripe_webhook(req, _DB(), sig_header)  # type: ignore[arg-type]
    assert called_fetch == []
    assert ws.stripe_subscription_id is None


def test_cf_failover_rejects_oversized_stream_before_json_decode(monkeypatch) -> None:
    monkeypatch.setattr(
        bf,
        "get_settings",
        lambda: Settings(
            app_env="test",
            cloudflare_browser_url="https://worker.example",
            cloudflare_browser_token="tok",
        ),
    )

    class _Resp:
        status_code = 200
        headers = {"content-length": "999999999"}

        def iter_bytes(self):  # pragma: no cover
            raise AssertionError("should fail on Content-Length before streaming body")

    @contextmanager
    def _stream(method, url, **kwargs):
        yield _Resp()

    monkeypatch.setattr(bf.httpx, "stream", _stream)
    with pytest.raises(bf.FetchError) as exc:
        bf._fetch_url_cf_browser("https://example.com", timeout_seconds=30, max_response_bytes=1024)
    assert exc.value.code == "response_too_large"


def test_domain_from_url_returns_unknown_for_schemeless_paths() -> None:
    assert domain_from_url("owner/repo") == "unknown"
    assert domain_from_url("not-a-url") == "unknown"


def test_s3_credentials_default_to_none_and_fail_closed_for_minioadmin(monkeypatch) -> None:
    s = Settings(app_env="development")
    assert s.s3_access_key is None
    assert s.s3_secret_key is None

    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("SECRET_KEY", "prod-secret-key")
    monkeypatch.setenv("INTERNAL_API_TOKEN", "prod-internal-token")
    monkeypatch.setenv("STORAGE_BACKEND", "s3")
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://r2.example.com")
    monkeypatch.setenv("S3_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("S3_SECRET_KEY", "minioadmin")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="minioadmin"):
            get_settings()
    finally:
        get_settings.cache_clear()

    # Non-"local" custom mode with S3 endpoint and missing creds must also fail closed.
    monkeypatch.setenv("STORAGE_BACKEND", "custom-s3")
    monkeypatch.delenv("S3_ACCESS_KEY", raising=False)
    monkeypatch.delenv("S3_SECRET_KEY", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="S3_ACCESS_KEY"):
            get_settings()
    finally:
        get_settings.cache_clear()
