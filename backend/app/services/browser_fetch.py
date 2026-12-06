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
from typing import TYPE_CHECKING

import httpx

from app.config import get_settings
from app.security.ssrf import (
    SSRFError,
    browser_host_resolver_arg,
    chromium_sandbox_enabled,
    is_same_browser_host,
    validate_url_for_fetch,
)
from app.services.fetcher import FetchError, FetchResult, detect_bot_challenge

if TYPE_CHECKING:
    pass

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
]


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
            try:
                browser = p.chromium.launch(
                    headless=True,
                    chromium_sandbox=chromium_sandbox_enabled(),
                    args=[
                        *_LAUNCH_ARGS,
                        browser_host_resolver_arg(validated),
                    ],
                )
            except Exception as launch_exc:  # noqa: BLE001
                msg = str(launch_exc)
                # NOTE: no boolean operators in this handler
                # (no-boolean-in-except scans the entire except subtree).
                if "Executable doesn't exist" in msg:
                    raise FetchError(
                        "internal_error",
                        "Playwright browsers missing/outdated. "
                        "Run: python -m playwright install chromium",
                    ) from launch_exc
                if "playwright install" in msg.lower():
                    raise FetchError(
                        "internal_error",
                        "Playwright browsers missing/outdated. "
                        "Run: python -m playwright install chromium",
                    ) from launch_exc
                raise
            context = None
            try:
                ua = (
                    settings.http_user_agent
                    if "bot" not in settings.http_user_agent.lower()
                    else _DEFAULT_BROWSER_UA
                )
                context = browser.new_context(
                    user_agent=ua,
                    java_script_enabled=True,
                    ignore_https_errors=False,
                    viewport={"width": 1920, "height": 1080},
                )
                page = context.new_page()
                page.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    window.navigator.chrome = { runtime: {} };
                """)

                def _route_handler(route, request):  # type: ignore[no-untyped-def]
                    if request.resource_type in _BLOCKED_RESOURCE_TYPES:
                        return route.abort()
                    try:
                        # Restrict the page to its pinned hostname; all other
                        # origins are blocked so they cannot become SSRF pivots.
                        if not is_same_browser_host(request.url, validated.hostname):
                            return route.abort()
                        # Same-host subresources are already DNS-pinned by Chromium's
                        # --host-resolver-rules; skip redundant blocking DNS lookups.
                        validate_url_for_fetch(request.url, resolve_dns=False)
                    except SSRFError:
                        return route.abort()
                    return route.continue_()

                page.route("**/*", _route_handler)

                response = page.goto(
                    validated.url,
                    wait_until="domcontentloaded",
                    timeout=timeout_ms,
                )
                try:
                    page.wait_for_load_state("networkidle", timeout=min(15_000, timeout_ms))
                except PlaywrightTimeout:
                    logger.debug("networkidle_timeout url=%s", validated.url)

                status = response.status if response is not None else 200
                challenge = detect_bot_challenge(
                    status_code=status,
                    headers=dict(response.headers) if response is not None else {},
                    text=page.content(),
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

                html = page.content()
                final_url = page.url
                content = html.encode("utf-8", errors="replace")
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception as close_exc:  # noqa: BLE001
                        logger.debug("context_close_failed error=%s", close_exc)
                try:
                    browser.close()
                except Exception as close_exc:  # noqa: BLE001
                    logger.debug("browser_close_failed error=%s", close_exc)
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
        cmd = [
            sys.executable,
            "-m",
            "app.services.playwright_job",
            "fetch",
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
            cmd.extend(["--wait-selector", wait_selector])

        env = os.environ.copy()
        env["WEB_OBSERVER_PLAYWRIGHT_CHILD"] = "1"
        backend_root = str(Path(__file__).resolve().parents[2])
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = backend_root if not prev_pp else f"{backend_root}{os.pathsep}{prev_pp}"

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=max(60, timeout_seconds + 30),
                env=env,
                cwd=backend_root,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise FetchError("read_timeout", "Browser fetch subprocess timed out") from exc

        if proc.returncode != 0:
            err_payload: dict = {}
            stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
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
            http_status = int(raw_status) if raw_status is not None else None
            raise FetchError(str(code), f"Browser fetch failed: {msg}", http_status=http_status)

        if not Path(out_path).is_file() or not Path(meta_path).is_file():
            raise FetchError("internal_error", "Browser fetch subprocess produced no output")

        try:
            content = Path(out_path).read_bytes()
            meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
            html = content.decode("utf-8", errors="replace")
            latency_ms = int(
                meta.get("latency_ms") or round((time.perf_counter() - started) * 1000)
            )
            status_code = int(meta.get("status_code") or 200)
        except (OSError, ValueError) as exc:
            # json.JSONDecodeError subclasses ValueError; OSError covers reads.
            raise FetchError(
                "internal_error", f"Invalid browser fetch subprocess metadata: {exc}"
            ) from exc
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


def _fetch_url_cf_browser(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
) -> FetchResult:
    """Fetch rendered HTML through the Cloudflare Browser Rendering Worker.

    The Worker (``workers/browser-failover``) runs headless Chromium on
    Cloudflare's edge — free tier caps that at ~10 min of browser time per UTC
    day, so this path is only used as a failover, never as the primary.
    Raises ``FetchError`` on any failure so the caller can fall back to local
    Playwright.
    """
    settings = get_settings()
    endpoint = (settings.cloudflare_browser_url or "").strip()
    token = (settings.cloudflare_browser_token or "").strip()
    if not endpoint:
        raise FetchError("internal_error", "Cloudflare browser failover not configured")

    # Same SSRF validation the local path applies: the target must be public.
    validated = validate_url_for_fetch(url, resolve_dns=True)

    started = time.perf_counter()
    # Workers free tier browser timeout is 60s; stay below it.
    cf_timeout_ms = min(timeout_seconds, 55) * 1000
    # Bound the raw JSON envelope before decoding so an oversized response
    # cannot blow memory before max_response_bytes is checked.
    max_json_bytes = max(max_response_bytes * 2 + 16_384, 65_536)
    raw_chunks = bytearray()
    try:
        with httpx.stream(
            "POST",
            endpoint.rstrip("/") + "/",
            json={"url": validated.url, "timeout_ms": cf_timeout_ms},
            headers={"X-CF-Failover-Token": token} if token else {},
            timeout=max(30, timeout_seconds + 15),
        ) as response:
            if response.status_code != 200:
                response.read()
                detail = response.text[:200]
                raise FetchError(
                    "internal_error",
                    f"Cloudflare browser worker returned {response.status_code}: {detail}",
                )
            content_len = response.headers.get("content-length")
            if content_len and content_len.isdigit() and int(content_len) > max_json_bytes:
                raise FetchError(
                    "response_too_large",
                    f"Worker response Content-Length {content_len} exceeds limit {max_json_bytes}",
                    http_status=response.status_code,
                )
            for chunk in response.iter_bytes():
                raw_chunks.extend(chunk)
                if len(raw_chunks) > max_json_bytes:
                    raise FetchError(
                        "response_too_large",
                        f"Worker response exceeds limit {max_json_bytes}",
                        http_status=response.status_code,
                    )
    except FetchError:
        raise
    except Exception as exc:  # noqa: BLE001 - any transport error = failover unavailable
        raise FetchError("internal_error", f"Cloudflare browser worker unreachable: {exc}") from exc

    import json

    try:
        payload = json.loads(bytes(raw_chunks))
        html = str(payload["html"])
        status_code = int(payload.get("status_code") or 200)
        final_url = str(payload.get("final_url") or url)
    except (KeyError, TypeError, ValueError) as exc:
        raise FetchError(
            "internal_error", f"Invalid Cloudflare browser worker payload: {exc}"
        ) from exc

    try:
        validate_url_for_fetch(final_url, resolve_dns=True)
    except SSRFError as exc:
        raise FetchError(exc.code, f"Final navigation URL blocked: {exc}") from exc

    content = html.encode("utf-8", errors="replace")
    if len(content) > max_response_bytes:
        raise FetchError(
            "response_too_large",
            f"Rendered content size {len(content)} exceeds limit {max_response_bytes}",
            http_status=status_code,
        )

    challenge = detect_bot_challenge(status_code=status_code, headers={}, text=html)
    if challenge:
        raise FetchError(
            "bot_challenge",
            f"Blocked while fetching {validated.url} via Cloudflare: {challenge}",
            http_status=status_code,
        )

    latency_ms = round((time.perf_counter() - started) * 1000)
    return FetchResult(
        final_url=final_url,
        status_code=status_code,
        content=content,
        text=html,
        content_type="text/html; charset=utf-8",
        latency_ms=latency_ms,
    )


def fetch_url_browser(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
    wait_selector: str | None = None,
    allow_cf_failover: bool = True,
) -> FetchResult:
    """Fetch page with headless Chromium. Applies SSRF checks on the target URL.

    Defaults to a subprocess so Dramatiq workers do not share Playwright pipes
    (Windows errno 9). Child process / WEB_OBSERVER_PLAYWRIGHT_INLINE runs inline.

    With a failover Worker configured (CLOUDFLARE_BROWSER_URL), a failed local
    fetch is retried once on Cloudflare's edge before the error is raised —
    local Playwright stays primary to conserve the worker's free browser-time
    quota (~10 min/day).
    """
    force_inline = os.environ.get("WEB_OBSERVER_PLAYWRIGHT_INLINE", "").strip() in {
        "1",
        "true",
        "yes",
    }
    is_child = os.environ.get("WEB_OBSERVER_PLAYWRIGHT_CHILD", "").strip() in {
        "1",
        "true",
        "yes",
    }
    cf_configured = bool((get_settings().cloudflare_browser_url or "").strip())
    try:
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
    except FetchError as local_exc:
        # Failover ladder (Phase 7): only in the parent process, only when
        # locally configured, and only on real fetch failures. A bot challenge
        # is endpoint-independent (both Chromium builds see the same 403), so
        # don't burn the edge quota; skipping inside the child subprocess avoids
        # calling the CF Worker twice when the parent retries on subprocess failure.
        if is_child:
            raise
        if local_exc.code == "bot_challenge":
            raise
        if not allow_cf_failover or bool((wait_selector or "").strip()):
            raise
        if not cf_configured:
            raise
        try:
            result = _fetch_url_cf_browser(
                url, timeout_seconds=timeout_seconds, max_response_bytes=max_response_bytes
            )
        except FetchError as cf_exc:
            logger.warning(
                "cf_browser_fetch_failed code=%s error=%s "
                "keeping_local_playwright_error url=%s local_error=%s",
                cf_exc.code,
                cf_exc,
                url,
                local_exc,
            )
            raise local_exc from cf_exc
        logger.info("cf_browser_failover_success url=%s local_error=%s", url, local_exc)
        return result
