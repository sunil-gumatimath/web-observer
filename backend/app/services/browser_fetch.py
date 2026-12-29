"""Playwright-based fetch for JS-rendered pages."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from app.config import get_settings
from app.security.ssrf import (
    SSRFError,
    browser_host_resolver_arg,
    chromium_sandbox_enabled,
    is_same_browser_origin,
    validate_url_for_fetch,
)
from app.services.fetcher import (
    FetchError,
    FetchResult,
    _decompress_bounded,
    _pinned_stream,
    detect_bot_challenge,
)

logger = logging.getLogger(__name__)

_BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}

_DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
]

_MAX_SUBPROCESS_OUTPUT_BYTES = 20 * 1024 * 1024
_MAX_ROUTE_REDIRECTS = 5
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_STRIPPED_REQUEST_HEADERS = frozenset(
    {"host", "content-length", "connection", "transfer-encoding", "accept-encoding"}
)
_STRIPPED_RESPONSE_HEADERS = frozenset(
    {"content-encoding", "transfer-encoding", "content-length", "connection"}
)


def _sanitized_request_headers(request: Any) -> dict[str, str]:
    raw = getattr(request, "headers", None) or {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        lk = str(k).lower()
        if lk in _STRIPPED_REQUEST_HEADERS:
            continue
        out[str(k)] = str(v)
    out.setdefault("Accept-Encoding", "identity")
    return out


def _fulfill_response_headers(
    raw_headers: Any, *, location_override: str | None = None
) -> dict[str, str]:
    items = (
        list(raw_headers.multi_items())
        if hasattr(raw_headers, "multi_items")
        else list((raw_headers or {}).items())
    )
    out: dict[str, str] = {}
    for k, v in items:
        lk = str(k).lower()
        if lk in _STRIPPED_RESPONSE_HEADERS:
            continue
        if lk == "location" and location_override is not None:
            continue
        if lk == "set-cookie":
            out["set-cookie"] = f"{out['set-cookie']}\n{v}" if "set-cookie" in out else str(v)
        elif lk in out:
            out[lk] = f"{out[lk]}, {v}"
        else:
            out[lk] = str(v)
    if location_override is not None:
        out["location"] = location_override
    return out


def fulfill_pinned_same_origin_route(
    route: Any,
    request: Any,
    *,
    pinned_url: str,
    max_response_bytes: int,
    deadline: float,
    doc_redirects: list[int],
    timeout_seconds: float,
) -> Any:
    """Fulfill a same-origin browser request via ``_pinned_stream`` with streaming byte caps.

    Avoids ``route.fetch()``, which bypasses Chromium's ``--host-resolver-rules``
    DNS pin and buffers full responses before Python can inspect their size.
    """
    current_url = request.url
    req_method = str(getattr(request, "method", "GET") or "GET").upper()
    is_doc_nav = request.resource_type == "document" and bool(
        getattr(request, "is_navigation_request", lambda: False)()
    )
    req_headers = _sanitized_request_headers(request)
    req_body: bytes | None = None
    if req_method not in ("GET", "HEAD"):
        post_buf = getattr(request, "post_data_buffer", None)
        if isinstance(post_buf, (bytes, bytearray)):
            req_body = bytes(post_buf)
        else:
            post_str = getattr(request, "post_data", None)
            if isinstance(post_str, str):
                req_body = post_str.encode("utf-8")

    try:
        for hop in range(_MAX_ROUTE_REDIRECTS + 1):
            if not is_same_browser_origin(current_url, pinned_url):
                return route.abort()
            validate_url_for_fetch(current_url, resolve_dns=True)
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return route.abort()
            attempt_cap = min(float(timeout_seconds), remaining)
            attempt_timeout = httpx.Timeout(
                attempt_cap,
                connect=min(10.0, attempt_cap),
                read=attempt_cap,
                write=attempt_cap,
                pool=attempt_cap,
            )
            with _pinned_stream(
                current_url,
                timeout=attempt_timeout,
                headers=req_headers,
                method=req_method,
                content=req_body,
                deadline=deadline,
            ) as resp:
                status_code = int(getattr(resp, "status_code", 0) or 0)
                headers = getattr(resp, "headers", None) or {}
                if status_code in _REDIRECT_STATUSES:
                    location = headers.get("location")
                    if not location or hop >= _MAX_ROUTE_REDIRECTS:
                        return route.abort()
                    next_url = urljoin(current_url, str(location).strip())
                    if not is_same_browser_origin(next_url, pinned_url):
                        return route.abort()
                    validate_url_for_fetch(next_url, resolve_dns=True)
                    if is_doc_nav:
                        if doc_redirects[0] >= _MAX_ROUTE_REDIRECTS:
                            return route.abort()
                        doc_redirects[0] += 1
                        return route.fulfill(
                            status=status_code,
                            headers=_fulfill_response_headers(headers, location_override=next_url),
                            body=b"",
                        )
                    if status_code == 303 and req_method != "HEAD":
                        req_method = "GET"
                        req_body = None
                    elif status_code in (301, 302) and req_method == "POST":
                        req_method = "GET"
                        req_body = None
                    if req_method in ("GET", "HEAD"):
                        req_headers = {
                            k: v for k, v in req_headers.items() if k.lower() != "content-type"
                        }
                    current_url = next_url
                    continue

                cl_raw = str(headers.get("content-length") or "").strip()
                if (
                    req_method != "HEAD"
                    and cl_raw.isascii()
                    and cl_raw.isdigit()
                    and int(cl_raw) > max_response_bytes
                ):
                    return route.abort()

                body = b""
                if req_method != "HEAD":
                    content_encoding = str(headers.get("content-encoding") or "").strip().lower()
                    use_raw = content_encoding not in ("", "identity")
                    iterator = resp.iter_raw() if use_raw else resp.iter_bytes()
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in iterator:
                        if time.perf_counter() >= deadline:
                            return route.abort()
                        total += len(chunk)
                        if total > max_response_bytes:
                            return route.abort()
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    if use_raw and body:
                        body = _decompress_bounded(
                            body,
                            content_encoding,
                            max_response_bytes=max_response_bytes,
                            status_code=status_code,
                        )
                return route.fulfill(
                    status=status_code,
                    headers=_fulfill_response_headers(headers),
                    body=body,
                )
        return route.abort()
    except Exception:  # noqa: BLE001 - fail closed on SSRF, redirect, or size errors
        return route.abort()


def playwright_exec_mode() -> tuple[bool, bool]:
    """Return ``(force_inline, is_child)`` flags controlling Playwright execution."""
    truthy = {"1", "true", "yes"}
    force_inline = os.environ.get("WEB_OBSERVER_PLAYWRIGHT_INLINE", "").strip() in truthy
    is_child = os.environ.get("WEB_OBSERVER_PLAYWRIGHT_CHILD", "").strip() in truthy
    return force_inline, is_child


def browser_user_agent(settings: Any) -> str:
    ua = settings.http_user_agent
    return ua if "bot" not in ua.lower() else _DEFAULT_BROWSER_UA


def open_stealth_browser_page(
    browser: Any, *, user_agent: str, viewport: dict[str, int]
) -> tuple[Any, Any]:
    context = browser.new_context(
        user_agent=user_agent,
        java_script_enabled=True,
        ignore_https_errors=False,
        service_workers="block",
        viewport=viewport,
    )
    page = context.new_page()
    page.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        window.navigator.chrome = { runtime: {} };
    """)
    return context, page


def install_browser_context_guards(
    context: Any,
    page: Any,
    *,
    route_handler: Any,
    pinned_url: str,
) -> None:
    """Enforce context-wide HTTP, WebSocket, and popup isolation for a pinned page."""
    context.route("**/*", route_handler)

    def _ws_handler(ws_route: Any) -> None:
        try:
            ws_url = str(getattr(ws_route, "url", "") or "")
            if is_same_browser_origin(ws_url, pinned_url, allow_websocket_schemes=True):
                http_equiv = ("https://" if ws_url.lower().startswith("wss://") else "http://") + (
                    ws_url.split("://", 1)[1]
                )
                validate_url_for_fetch(http_equiv, resolve_dns=False)
                ws_route.connect_to_server()
                return
        except Exception:  # noqa: BLE001 - fail closed on any malformed or blocked WebSocket
            pass
        try:
            ws_route.close(code=1008, reason="Blocked")
        except Exception:  # noqa: BLE001
            pass

    context.route_web_socket("**/*", _ws_handler)

    def _close_popup(extra_page: Any) -> None:
        if extra_page is page:
            return
        try:
            extra_page.close()
        except Exception:  # noqa: BLE001
            pass

    context.on("page", _close_popup)
    if hasattr(page, "on"):
        page.on("popup", _close_popup)


def verify_browser_navigation_origin(page: Any, response: Any, *, pinned_url: str) -> None:
    """Fail closed if a browser navigation or redirect chain left *pinned_url*'s origin."""
    hops: list[str] = []
    req = getattr(response, "request", None) if response is not None else None
    seen = 0
    while req is not None and seen < 20:
        raw_req_url = getattr(req, "url", None)
        if isinstance(raw_req_url, str) and raw_req_url:
            hops.append(raw_req_url)
        req = getattr(req, "redirected_from", None)
        seen += 1
    raw_page_url = getattr(page, "url", None)
    if isinstance(raw_page_url, str) and raw_page_url and raw_page_url != "about:blank":
        hops.append(raw_page_url)
    for hop in hops:
        try:
            if not is_same_browser_origin(hop, pinned_url):
                raise FetchError("redirect_blocked", "Browser navigated outside pinned origin")
            validate_url_for_fetch(hop, resolve_dns=False)
        except SSRFError as exc:
            raise FetchError("redirect_blocked", str(exc)) from exc


def close_browser_quietly(context: Any, browser: Any) -> None:
    if context is not None:
        try:
            context.close()
        except Exception as close_exc:  # noqa: BLE001
            logger.debug("context_close_failed error=%s", close_exc)
    try:
        browser.close()
    except Exception as close_exc:  # noqa: BLE001
        logger.debug("browser_close_failed error=%s", close_exc)


def launch_pinned_chromium(p, validated, *, args: list[str]):  # type: ignore[no-untyped-def]
    """Launch Chromium pinned to validated DNS answers with clear error mapping."""
    try:
        return p.chromium.launch(
            headless=True,
            chromium_sandbox=chromium_sandbox_enabled(),
            args=[
                *args,
                browser_host_resolver_arg(validated),
            ],
        )
    except Exception as launch_exc:  # noqa: BLE001
        msg = str(launch_exc)
        lowered = msg.lower()
        # NOTE: no boolean operators in this handler
        # (no-boolean-in-except scans the entire except subtree).
        if "Executable doesn't exist" in msg:
            raise FetchError(
                "internal_error",
                "Playwright browsers missing/outdated. Run: python -m playwright install chromium",
            ) from launch_exc
        if "playwright install" in lowered:
            raise FetchError(
                "internal_error",
                "Playwright browsers missing/outdated. Run: python -m playwright install chromium",
            ) from launch_exc
        if "usable sandbox" in lowered:
            raise FetchError(
                "internal_error",
                "Chromium OS sandbox cannot start in this container runtime. "
                "Set WEB_OBSERVER_CHROMIUM_NO_SANDBOX=true or enable unprivileged user namespaces.",
            ) from launch_exc
        if chromium_sandbox_enabled():
            if "no-sandbox" in lowered:
                raise FetchError(
                    "internal_error",
                    "Chromium OS sandbox cannot start in this container runtime. "
                    "Set WEB_OBSERVER_CHROMIUM_NO_SANDBOX=true or enable unprivileged user namespaces.",
                ) from launch_exc
        raise


def _fetch_url_browser_inline(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    wait_selector: str | None = None,
) -> FetchResult:
    """In-process Playwright fetch. Prefer fetch_url_browser() (subprocess by default)."""
    settings = get_settings()
    validated = validate_url_for_fetch(url, resolve_dns=True)

    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise FetchError(
            "internal_error",
            "Playwright is not installed. Install playwright and browser binaries.",
        ) from exc

    timeout_ms = max(5_000, timeout_seconds * 1000)
    started = time.perf_counter()

    try:
        with sync_playwright() as p:
            browser = launch_pinned_chromium(p, validated, args=_LAUNCH_ARGS)
            context = None
            try:
                context, page = open_stealth_browser_page(
                    browser,
                    user_agent=browser_user_agent(settings),
                    viewport={"width": 1920, "height": 1080},
                )

                doc_redirects = [0]
                route_deadline = time.perf_counter() + max(10.0, float(timeout_seconds))

                def _route_handler(route, request):  # type: ignore[no-untyped-def]
                    if request.resource_type in _BLOCKED_RESOURCE_TYPES:
                        return route.abort()
                    return fulfill_pinned_same_origin_route(
                        route,
                        request,
                        pinned_url=validated.url,
                        max_response_bytes=max_response_bytes,
                        deadline=route_deadline,
                        doc_redirects=doc_redirects,
                        timeout_seconds=timeout_seconds,
                    )

                install_browser_context_guards(
                    context,
                    page,
                    route_handler=_route_handler,
                    pinned_url=validated.url,
                )

                response = page.goto(
                    validated.url,
                    wait_until="domcontentloaded",
                    timeout=timeout_ms,
                )
                verify_browser_navigation_origin(page, response, pinned_url=validated.url)
                try:
                    page.wait_for_load_state("networkidle", timeout=min(15_000, timeout_ms))
                except PlaywrightTimeout:
                    logger.debug("networkidle_timeout url=%s", validated.url)
                verify_browser_navigation_origin(page, response, pinned_url=validated.url)

                status = response.status if response is not None else 200
                html = page.content()
                challenge = detect_bot_challenge(
                    status_code=status,
                    headers=dict(response.headers) if response is not None else {},
                    text=html,
                )
                if challenge:
                    raise FetchError(
                        "bot_challenge",
                        f"Blocked while fetching {validated.url}: {challenge}. "
                        "The site requires a real browser session; try a "
                        "non-headless browser with an existing login session.",
                        http_status=status,
                    )

                if wait_selector:
                    page.wait_for_selector(wait_selector, timeout=min(30_000, timeout_ms))
                    verify_browser_navigation_origin(page, response, pinned_url=validated.url)
                    html = page.content()

                final_url = page.url
                content = html.encode("utf-8", errors="replace")
            finally:
                close_browser_quietly(context, browser)
    # pi-lens-ignore: unreachable-except - sibling exceptions
    except PlaywrightTimeout as exc:
        raise FetchError("read_timeout", f"Browser timeout: {exc}") from exc
    # pi-lens-ignore: unreachable-except - sibling exceptions
    except SSRFError as exc:
        raise FetchError(exc.code, str(exc)) from exc
    except FetchError:
        raise
    except Exception as exc:  # noqa: BLE001
        err = str(exc)
        # NOTE: no boolean operators in this handler (no-boolean-in-except).
        if "Bad file descriptor" in err:
            raise FetchError(
                "internal_error",
                "Browser fetch failed (Playwright process error). "
                "Restart the browser worker with --threads 1.",
            ) from exc
        if "errno 9" in err.lower():
            raise FetchError(
                "internal_error",
                "Browser fetch failed (Playwright process error). "
                "Restart the browser worker with --threads 1.",
            ) from exc
        raise FetchError("internal_error", f"Browser fetch failed: {exc}") from exc

    if len(content) > max_response_bytes:
        raise FetchError(
            "response_too_large",
            f"Rendered content size {len(content)} exceeds limit {max_response_bytes}",
            http_status=status,
        )

    try:
        validate_url_for_fetch(final_url, resolve_dns=True)
    except SSRFError as exc:
        raise FetchError(exc.code, f"Final navigation URL blocked: {exc}") from exc

    latency_ms = round((time.perf_counter() - started) * 1000)
    return FetchResult(
        final_url=final_url,
        status_code=status,
        content=content,
        text=html,
        content_type="text/html; charset=utf-8",
        latency_ms=latency_ms,
    )


def run_playwright_job(
    subcommand: str,
    args: list[str],
    *,
    out_path: str,
    meta_path: str,
    timeout_seconds: int,
    error_prefix: str,
    max_output_bytes: int = _MAX_SUBPROCESS_OUTPUT_BYTES,
    runner: Any = None,
) -> tuple[bytes, dict]:
    """Run ``app.services.playwright_job`` in an isolated Python subprocess."""
    cmd = [sys.executable, "-m", "app.services.playwright_job", subcommand, *args]
    allow_env = (
        "PATH",
        "HOME",
        "USER",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "TZ",
        "SYSTEMROOT",
        "WINDIR",
        "LOCALAPPDATA",
        "APPDATA",
        "PLAYWRIGHT_BROWSERS_PATH",
        "WEB_OBSERVER_CHROMIUM_NO_SANDBOX",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    )
    env = {k: os.environ[k] for k in allow_env if k in os.environ}
    env["WEB_OBSERVER_PLAYWRIGHT_CHILD"] = "1"
    backend_root = str(Path(__file__).resolve().parents[2])
    prev_pp = os.environ.get("PYTHONPATH", "")
    env["PYTHONPATH"] = backend_root if not prev_pp else f"{backend_root}{os.pathsep}{prev_pp}"

    run_fn = runner or subprocess.run
    timeout_limit = max(90, timeout_seconds + 60)
    if runner is not None:
        try:
            proc = run_fn(
                cmd,
                capture_output=True,
                timeout=timeout_limit,
                env=env,
                cwd=backend_root,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise FetchError("read_timeout", f"{error_prefix} subprocess timed out") from exc
    else:
        popen_kwargs: dict[str, Any] = {}
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        proc_obj = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=backend_root,
            **popen_kwargs,
        )

        def _kill_process_tree() -> None:
            if os.name != "nt":
                import signal

                try:
                    os.killpg(proc_obj.pid, signal.SIGKILL)
                except OSError:
                    proc_obj.kill()
            else:
                try:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc_obj.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                    )
                except Exception:  # noqa: BLE001
                    proc_obj.kill()

        try:
            stdout_b, stderr_b = proc_obj.communicate(timeout=timeout_limit)
        except subprocess.TimeoutExpired as exc:
            _kill_process_tree()
            try:
                proc_obj.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            raise FetchError("read_timeout", f"{error_prefix} subprocess timed out") from exc
        except BaseException:
            # Ensure Dramatiq TimeLimitExceeded or other interrupts don't orphan Chromium.
            _kill_process_tree()
            try:
                proc_obj.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            raise
        proc = subprocess.CompletedProcess(
            cmd, proc_obj.returncode, stdout=stdout_b, stderr=stderr_b
        )

    if proc.returncode != 0:
        err_payload: dict = {}
        raw_stderr: bytes | str | None = proc.stderr
        raw_stdout: bytes | str | None = proc.stdout
        stderr = (
            raw_stderr.decode("utf-8", errors="replace")
            if isinstance(raw_stderr, (bytes, bytearray))
            else (raw_stderr or "")
        ).strip()
        stdout = (
            raw_stdout.decode("utf-8", errors="replace")
            if isinstance(raw_stdout, (bytes, bytearray))
            else (raw_stdout or "")
        ).strip()
        for blob in (stderr, stdout):
            if not blob:
                continue
            for line in reversed(blob.splitlines()):
                line = line.strip()
                if line.startswith("{") and "error" in line:
                    try:
                        err_payload = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
            if err_payload:
                break
        code = err_payload.get("error_code") or "internal_error"
        msg = err_payload.get("error") or stderr or stdout or f"exit {proc.returncode}"
        raw_status = err_payload.get("http_status")
        try:
            http_status = int(raw_status) if raw_status is not None else None
        except (TypeError, ValueError):
            http_status = None
        raise FetchError(str(code), f"{error_prefix} failed: {msg}", http_status=http_status)

    out_file = Path(out_path)
    meta_file = Path(meta_path)
    if not out_file.is_file() or not meta_file.is_file():
        raise FetchError("internal_error", f"{error_prefix} subprocess produced no output")

    try:
        out_size = out_file.stat().st_size
        meta_size = meta_file.stat().st_size
    except OSError as exc:
        raise FetchError(
            "internal_error", f"Invalid {error_prefix.lower()} subprocess metadata: {exc}"
        ) from exc
    if out_size > max_output_bytes:
        raise FetchError(
            "response_too_large",
            f"{error_prefix} output size {out_size} exceeds limit {max_output_bytes}",
        )
    if meta_size > _MAX_SUBPROCESS_OUTPUT_BYTES:
        raise FetchError(
            "response_too_large",
            f"{error_prefix} metadata size {meta_size} exceeds limit {_MAX_SUBPROCESS_OUTPUT_BYTES}",
        )

    try:
        content = out_file.read_bytes()
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FetchError(
            "internal_error", f"Invalid {error_prefix.lower()} subprocess metadata: {exc}"
        ) from exc
    return content, meta


def _fetch_url_browser_subprocess(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    wait_selector: str | None = None,
) -> FetchResult:
    validate_url_for_fetch(url, resolve_dns=True)
    started = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="wo-browser-") as tmp:
        out_path = str(Path(tmp) / "body.bin")
        meta_path = str(Path(tmp) / "meta.json")
        args = [
            "--url",
            url,
            "--out",
            out_path,
            "--meta",
            meta_path,
            "--timeout",
            str(timeout_seconds),
            "--max-bytes",
            str(max_response_bytes),
        ]
        if wait_selector:
            args.append(f"--wait-selector={wait_selector}")

        content, meta = run_playwright_job(
            "fetch",
            args,
            out_path=out_path,
            meta_path=meta_path,
            timeout_seconds=timeout_seconds,
            error_prefix="Browser fetch",
            max_output_bytes=max(1024, max_response_bytes * 2),
        )
        html = content.decode("utf-8", errors="replace")
        latency_ms = int(meta.get("latency_ms") or round((time.perf_counter() - started) * 1000))
        status_code = int(meta.get("status_code") or 200)
        final_url = str(meta.get("final_url") or url)
        try:
            validate_url_for_fetch(final_url, resolve_dns=True)
        except SSRFError as exc:
            raise FetchError(exc.code, f"Final navigation URL blocked: {exc}") from exc
        return FetchResult(
            final_url=final_url,
            status_code=status_code,
            content=content,
            text=html,
            content_type=str(meta.get("content_type") or "text/html; charset=utf-8"),
            latency_ms=latency_ms,
        )


def fetch_url_browser(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    wait_selector: str | None = None,
) -> FetchResult:
    """Fetch page with headless Chromium. Applies SSRF checks on the target URL.

    Defaults to a subprocess so Dramatiq workers do not share Playwright pipes
    (Windows errno 9). Child process / WEB_OBSERVER_PLAYWRIGHT_INLINE runs inline.
    """
    force_inline, is_child = playwright_exec_mode()
    if force_inline or is_child:
        return _fetch_url_browser_inline(
            url,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            wait_selector=wait_selector,
        )
    return _fetch_url_browser_subprocess(
        url,
        timeout_seconds=timeout_seconds,
        max_response_bytes=max_response_bytes,
        wait_selector=wait_selector,
    )
