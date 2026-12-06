"""Screenshot capture helpers and perceptual hashing."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.security.ssrf import (
    browser_host_resolver_arg,
    chromium_sandbox_enabled,
    is_same_browser_host,
    validate_url_for_fetch,
)
from app.services.fetcher import FetchError, FetchResult, detect_bot_challenge

logger = logging.getLogger(__name__)


def average_hash(image_bytes: bytes, *, hash_size: int = 8) -> str:
    """Compute a simple average hash (aHash) hex string using Pillow."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise FetchError("internal_error", "Pillow is required for visual monitoring") from exc

    with Image.open(io.BytesIO(image_bytes)) as opened:
        img = opened.convert("L").resize((hash_size, hash_size), Image.Resampling.LANCZOS)
        pixels = list(img.tobytes())
    avg = sum(pixels) / len(pixels)
    bits = "".join("1" if p >= avg else "0" for p in pixels)
    # pack to hex
    value = int(bits, 2)
    width = (hash_size * hash_size + 3) // 4
    return f"{value:0{width}x}"


def hamming_distance_hex(a: str, b: str) -> int:
    if len(a) != len(b):
        # pad shorter
        m = max(len(a), len(b))
        a = a.zfill(m)
        b = b.zfill(m)
    ai = int(a, 16)
    bi = int(b, 16)
    return (ai ^ bi).bit_count()


# --- DCT perceptual hash (pHash) -------------------------------------------
#
# Why not aHash: the average hash compares every pixel against the image
# mean, so for a text-heavy page (mostly white background) nearly every bit
# is 1 and the digest barely moves. Measured on a real rendered page,
# rewriting a single headline changed the aHash by 1-2 bits out of 64 and
# removing a list item by 2 — i.e. every genuine edit stayed *below* the
# "similar" threshold and was silently reported as "no change".
#
# pHash compares the low-frequency 2D DCT spectrum instead, which reacts to
# localised layout/text changes. On the same real page the rewrite moved
# 12-36 bits, while two captures of an unchanged page are bit-identical
# (distance 0) even across separate browser launches.
_PHASH_INPUT_SIZE = 32
_PHASH_LOW_FREQ = 16  # 16x16 = 256 bits


def _dct_2d_low_freq(pixels: list[int], size: int, low_freq: int) -> list[list[float]]:
    """Low-frequency block of the 2D DCT-II of a square grayscale image.

    Pure Python on purpose: numpy is not a dependency of this project and a
    32x32 DCT is a few milliseconds of work per capture.
    """
    cos_table = [
        [math.cos(math.pi * (2 * i + 1) * k / (2 * size)) for i in range(size)] for k in range(size)
    ]
    # rows[r][k] = DCT along the row axis
    rows: list[list[float]] = []
    for r in range(size):
        row = pixels[r * size : (r + 1) * size]
        rows.append([sum(row[i] * cos_table[k][i] for i in range(size)) for k in range(size)])
    # cols[c][k] = DCT along the column axis of the row-transformed matrix
    cols: list[list[float]] = []
    for c in range(size):
        col = [rows[r][c] for r in range(size)]
        cols.append([sum(col[i] * cos_table[k][i] for i in range(size)) for k in range(size)])
    # cols[c][k_row] == D[k_row][k_col]
    return [[cols[c][k] for c in range(low_freq)] for k in range(low_freq)]


def perceptual_hash(
    image_bytes: bytes,
    *,
    input_size: int = _PHASH_INPUT_SIZE,
    low_freq: int = _PHASH_LOW_FREQ,
) -> str:
    """Compute a DCT perceptual hash (pHash) hex string using Pillow."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise FetchError("internal_error", "Pillow is required for visual monitoring") from exc

    with Image.open(io.BytesIO(image_bytes)) as opened:
        img = opened.convert("L").resize((input_size, input_size), Image.Resampling.LANCZOS)
        pixels = list(img.tobytes())
    low = _dct_2d_low_freq(pixels, input_size, low_freq)
    # Median of the AC coefficients decides which blocks are "darker" than
    # the average — the standard pHash construction.
    ac = [low[r][c] for r in range(low_freq) for c in range(low_freq) if (r or c)]
    med = sorted(ac)[len(ac) // 2]
    value = 0
    for r in range(low_freq):
        for c in range(low_freq):
            value = (value << 1) | (1 if low[r][c] > med else 0)
    width = (low_freq * low_freq + 3) // 4
    return f"{value:0{width}x}"


@dataclass
class VisualCapture:
    png_bytes: bytes
    ahash: str
    sha256: str
    width: int
    height: int
    # DCT perceptual hash (hex). Empty only for legacy captures produced
    # before pHash existed; the pipeline falls back to the aHash then.
    phash: str = ""
    html: str | None = None
    final_url: str | None = None
    status_code: int = 200


# Bounds for full-page screenshot captures and advisory preview attachments.
# Prevents very tall pages from producing multi-megabyte PNGs per change.
MAX_SCREENSHOT_HEIGHT_PX = 6_000
MAX_SCREENSHOT_BYTES = 2_000_000


def encode_bounded_screenshot(
    png_bytes: bytes,
    *,
    max_bytes: int = MAX_SCREENSHOT_BYTES,
) -> tuple[bytes, str] | None:
    """Return ``(bytes, content_type)`` within *max_bytes*, or ``None`` if over cap.

    Normal-sized captures stay PNG untouched. Oversized PNGs are re-encoded as
    WebP/JPEG before giving up so tall-page previews remain viewable without
    unbounded object storage growth.
    """
    if len(png_bytes) <= max_bytes:
        return png_bytes, "image/png"
    try:
        from PIL import Image
    except ImportError:
        return None

    try:
        with Image.open(io.BytesIO(png_bytes)) as opened:
            img = opened if opened.mode in ("RGB", "RGBA") else opened.convert("RGB")
            rgb = img.convert("RGB")
            for fmt, mime, quality in (
                ("WEBP", "image/webp", 82),
                ("JPEG", "image/jpeg", 82),
                ("WEBP", "image/webp", 65),
                ("JPEG", "image/jpeg", 65),
            ):
                try:
                    buf = io.BytesIO()
                    target = img if fmt == "WEBP" else rgb
                    target.save(buf, format=fmt, quality=quality, optimize=True)
                    encoded = buf.getvalue()
                    if len(encoded) <= max_bytes:
                        return encoded, mime
                except Exception as exc:  # noqa: BLE001 - try remaining formats (e.g. WebP 16383px limit)
                    logger.debug("screenshot_format_encode_failed format=%s error=%s", fmt, exc)
    except Exception as exc:  # noqa: BLE001 - best-effort compression
        logger.warning("screenshot_compress_failed error=%s", exc)
    return None


# Normalized text recorded when a visual monitor's clip selector no longer
# matches anything on the page. The watched region vanishing is a change once a
# baseline exists, not a broken check — repeating the same marker keeps later
# runs "unchanged" instead of alerting forever.
REGION_MISSING_MARKER = "(watched region missing)"


_DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-extensions",
]


def _launch_chromium(p, validated):  # type: ignore[no-untyped-def]
    """Launch Chromium pinned to the DNS result validated for this page."""
    try:
        return p.chromium.launch(
            headless=True,
            chromium_sandbox=chromium_sandbox_enabled(),
            args=[
                *_LAUNCH_ARGS,
                browser_host_resolver_arg(validated),
            ],
        )
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        # NOTE: no boolean operators in this handler (no-boolean-in-except).
        if "Executable doesn't exist" in msg:
            raise FetchError(
                "internal_error",
                "Playwright browsers are missing or outdated. "
                "Run: python -m playwright install chromium",
            ) from exc
        if "playwright install" in msg.lower():
            raise FetchError(
                "internal_error",
                "Playwright browsers are missing or outdated. "
                "Run: python -m playwright install chromium",
            ) from exc
        raise


_PUBLIC_ASSET_TYPES = {"stylesheet", "image", "font", "script", "xhr", "fetch"}
_MAX_PUBLIC_ASSETS_PER_CAPTURE = 60
_IGNORED_TRACKER_HOSTS = {
    "www.googletagmanager.com",
    "www.google-analytics.com",
    "analytics.google.com",
    "connect.facebook.net",
    "static.hotjar.com",
}


def _is_ignored_tracker_url(url: str) -> bool:
    """True for third-party analytics hosts that should never burn preview asset slots."""
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host in _IGNORED_TRACKER_HOSTS


def _mask_ignore_selectors(page, ignore_selectors: list[str] | None) -> None:
    """Hide volatile DOM regions before taking a visual screenshot."""
    safe: list[str] = []
    for raw in (ignore_selectors or [])[:20]:
        sel = str(raw or "").strip()
        if not sel or len(sel) > 300 or any(ch in sel for ch in ("\r", "\n", "\x00")):
            continue
        safe.append(sel)
    if not safe:
        return
    try:
        page.evaluate(
            """(selectors) => {
                for (const sel of selectors) {
                    try {
                        for (const el of document.querySelectorAll(sel)) {
                            el.style.setProperty('visibility', 'hidden', 'important');
                        }
                    } catch (e) {}
                }
            }""",
            safe,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort mask
        logger.debug("visual_ignore_mask_failed error=%s", exc)


def build_visual_diff_png(prev_png: bytes, new_png: bytes) -> bytes | None:
    """Render a pixel-diff highlight PNG highlighting changed regions in red.

    Returns ``None`` when both images are pixel-identical.
    """
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return None
    if not prev_png or not new_png:
        return None

    with Image.open(io.BytesIO(prev_png)) as im1_raw, Image.open(io.BytesIO(new_png)) as im2_raw:
        im1 = im1_raw.convert("RGB")
        im2 = im2_raw.convert("RGB")
        if im1.size != im2.size:
            w = max(im1.width, im2.width)
            h = max(im1.height, im2.height)
            bg = (245, 245, 245)
            p1 = Image.new("RGB", (w, h), bg)
            p1.paste(im1, (0, 0))
            p2 = Image.new("RGB", (w, h), bg)
            p2.paste(im2, (0, 0))
            im1, im2 = p1, p2

        diff = ImageChops.difference(im1, im2)
        r_ch, g_ch, b_ch = diff.split()
        max_diff = ImageChops.lighter(r_ch, ImageChops.lighter(g_ch, b_ch))
        diff_lut = [175 if i > 12 else 0 for i in range(256)]
        mask = max_diff.point(diff_lut)
        if mask.getbbox() is None:
            return None

        red_overlay = Image.new("RGB", im2.size, (239, 68, 68))
        highlighted = Image.composite(red_overlay, im2, mask)
        out = io.BytesIO()
        highlighted.save(out, format="PNG")
        return out.getvalue()


def _capture_screenshot_inline(
    url: str,
    *,
    timeout_seconds: int = 45,
    full_page: bool = True,
    clip_selector: str | None = None,
    wait_selector: str | None = None,
    ignore_selectors: list[str] | None = None,
    allow_public_assets: bool = False,
    extract_html: bool = False,
    max_height_px: int | None = None,
) -> VisualCapture:
    """In-process Playwright capture. Prefer capture_screenshot() which isolates via subprocess."""
    validated = validate_url_for_fetch(url, resolve_dns=True)
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise FetchError("internal_error", "Playwright required for visual monitoring") from exc

    timeout_ms = max(10_000, timeout_seconds * 1000)
    png: bytes
    captured_html: str | None = None
    final_nav_url: str | None = None
    nav_status = 200
    try:
        with sync_playwright() as p:
            browser = _launch_chromium(p, validated)
            context = None
            try:
                context = browser.new_context(
                    user_agent=_DEFAULT_BROWSER_UA,
                    viewport={"width": 1280, "height": 720},
                    ignore_https_errors=False,
                )
                page = context.new_page()
                page.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    window.navigator.chrome = { runtime: {} };
                """)
                asset_cache: dict[str, tuple[int, bytes, str]] = {}
                asset_count = [0]

                def _route_handler(route, request):  # type: ignore[no-untyped-def]
                    req_url = request.url
                    if req_url.startswith(("data:", "blob:", "about:")):
                        return route.continue_()
                    try:
                        is_public_get = (
                            allow_public_assets
                            and request.method == "GET"
                            and request.resource_type in _PUBLIC_ASSET_TYPES
                            and req_url.startswith(("http://", "https://"))
                            and not _is_ignored_tracker_url(req_url)
                        )
                        if is_public_get:
                            cached = asset_cache.get(req_url)
                            if cached is not None:
                                status, body, ctype = cached
                                return route.fulfill(status=status, body=body, content_type=ctype)
                        if is_same_browser_host(req_url, validated.hostname):
                            validate_url_for_fetch(req_url, resolve_dns=True)
                            return route.continue_()
                        if is_public_get:
                            if asset_count[0] >= _MAX_PUBLIC_ASSETS_PER_CAPTURE:
                                return route.abort()
                            asset_count[0] += 1
                            from app.services.fetcher import fetch_binary

                            res = fetch_binary(
                                req_url,
                                timeout_seconds=4,
                                max_response_bytes=2_000_000,
                            )
                            ctype = res.content_type or "application/octet-stream"
                            final_res_url = res.final_url or req_url
                            asset_cache[final_res_url] = (res.status_code, res.content, ctype)
                            if (
                                request.resource_type == "stylesheet"
                                and final_res_url.rstrip("/") != req_url.rstrip("/")
                                and final_res_url.startswith(("http://", "https://"))
                            ):
                                return route.fulfill(
                                    status=302,
                                    headers={"Location": final_res_url},
                                )
                            asset_cache[req_url] = (res.status_code, res.content, ctype)
                            return route.fulfill(
                                status=res.status_code,
                                body=res.content,
                                content_type=ctype,
                            )
                        return route.abort()
                    except Exception:
                        return route.abort()

                page.route("**/*", _route_handler)
                response = page.goto(
                    validated.url, wait_until="domcontentloaded", timeout=timeout_ms
                )
                try:
                    page.wait_for_load_state("networkidle", timeout=min(20_000, timeout_ms))
                except PlaywrightTimeout:
                    # Best-effort: sites with long-lived connections never
                    # reach networkidle, so a timeout here is not an error.
                    logger.debug("networkidle_timeout url=%s", validated.url)

                # Sites with long-lived connections never reach networkidle.
                page.wait_for_timeout(1500)

                if wait_selector:
                    try:
                        page.wait_for_selector(
                            wait_selector, state="attached", timeout=min(15_000, timeout_ms)
                        )
                    except PlaywrightTimeout:
                        logger.debug(
                            "wait_selector_timeout selector=%s url=%s", wait_selector, validated.url
                        )

                nav_status = response.status if response is not None else 200
                resp_headers = dict(response.headers) if response is not None else {}
                page_html = page.content()
                challenge = detect_bot_challenge(
                    status_code=nav_status,
                    headers=resp_headers,
                    text=page_html,
                )
                if challenge:
                    raise FetchError(
                        "bot_challenge",
                        f"Blocked while capturing {validated.url}: {challenge}. "
                        "The site requires a real browser session.",
                        http_status=nav_status,
                    )
                if extract_html:
                    captured_html = page_html[:256_000]
                    final_nav_url = page.url

                if ignore_selectors:
                    _mask_ignore_selectors(page, ignore_selectors)

                if clip_selector:
                    loc = page.locator(clip_selector).first
                    try:
                        loc.wait_for(timeout=min(15_000, timeout_ms))
                    except PlaywrightTimeout as exc:
                        # A renamed/removed region is a specific, readable
                        # outcome (the workers report it as a change once a
                        # baseline exists), not a generic time-out.
                        raise FetchError(
                            "clip_selector_not_found",
                            f"Clip selector {clip_selector!r} matched nothing on {validated.url}",
                        ) from exc
                    png = loc.screenshot(type="png")
                else:
                    use_clip = False
                    if full_page and max_height_px is not None:
                        try:
                            scroll_h = page.evaluate(
                                "document.documentElement ? document.documentElement.scrollHeight : 0"
                            )
                            if isinstance(scroll_h, (int, float)) and scroll_h > max_height_px:
                                use_clip = True
                        except Exception:  # noqa: BLE001 - height probe is best-effort
                            pass
                    try:
                        if use_clip and max_height_px is not None:
                            png = page.screenshot(
                                type="png",
                                full_page=full_page,
                                clip={
                                    "x": 0,
                                    "y": 0,
                                    "width": 1280,
                                    "height": max_height_px,
                                },
                            )
                        else:
                            png = page.screenshot(type="png", full_page=full_page)
                    except Exception as shot_exc:  # noqa: BLE001
                        logger.warning(
                            "full_page_screenshot_failed error=%s; using viewport",
                            shot_exc,
                        )
                        png = page.screenshot(type="png", full_page=False)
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
        raise FetchError("read_timeout", f"Visual capture timeout: {exc}") from exc
    except FetchError:
        raise
    except Exception as exc:  # noqa: BLE001
        err = str(exc)
        # NOTE: no boolean operators in this handler (no-boolean-in-except).
        if "Bad file descriptor" in err:
            raise FetchError(
                "internal_error",
                "Screenshot failed (Playwright process error / bad file descriptor). "
                "If this persists, restart the browser worker: "
                "dramatiq app.workers --queues browser_checks --processes 1 --threads 1",
            ) from exc
        if "errno 9" in err.lower():
            raise FetchError(
                "internal_error",
                "Screenshot failed (Playwright process error / bad file descriptor). "
                "If this persists, restart the browser worker: "
                "dramatiq app.workers --queues browser_checks --processes 1 --threads 1",
            ) from exc
        raise FetchError("internal_error", f"Screenshot failed: {exc}") from exc

    return _capture_from_png(
        png,
        html=captured_html,
        final_url=final_nav_url,
        status_code=nav_status,
    )


def _capture_screenshot_subprocess(
    url: str,
    *,
    timeout_seconds: int = 45,
    full_page: bool = True,
    clip_selector: str | None = None,
    wait_selector: str | None = None,
    ignore_selectors: list[str] | None = None,
    allow_public_assets: bool = False,
    extract_html: bool = False,
    max_height_px: int | None = None,
) -> VisualCapture:
    """Run capture in a fresh Python process (avoids Dramatiq/Windows FD issues)."""
    # SSRF before spawning
    validate_url_for_fetch(url, resolve_dns=True)

    with tempfile.TemporaryDirectory(prefix="wo-visual-") as tmp:
        out_png = str(Path(tmp) / "shot.png")
        meta_path = str(Path(tmp) / "meta.json")
        cmd = [
            sys.executable,
            "-m",
            "app.services.playwright_job",
            "screenshot",
            "--url",
            url,
            "--out",
            out_png,
            "--meta",
            meta_path,
            "--timeout",
            str(timeout_seconds),
            "--full-page" if full_page else "--no-full-page",
        ]
        if clip_selector:
            cmd.extend(["--clip-selector", clip_selector])
        if wait_selector:
            cmd.extend(["--wait-selector", wait_selector])
        for sel in (ignore_selectors or [])[:20]:
            cleaned_sel = str(sel or "").strip()
            if cleaned_sel:
                cmd.extend(["--ignore-selector", cleaned_sel])
        if allow_public_assets:
            cmd.append("--allow-public-assets")
        if extract_html:
            cmd.append("--extract-html")
        if max_height_px is not None:
            cmd.extend(["--max-height", str(max_height_px)])

        env = os.environ.copy()
        env["WEB_OBSERVER_PLAYWRIGHT_CHILD"] = "1"
        # Ensure backend package root is on path when workers spawn children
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
            raise FetchError("read_timeout", "Visual capture subprocess timed out") from exc

        if proc.returncode != 0:
            err_payload: dict = {}
            stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
            for blob in (stderr, stdout):
                if not blob:
                    continue
                # last line may be JSON error from playwright_job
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
            raise FetchError(str(code), f"Screenshot failed: {msg}", http_status=http_status)

        if not Path(out_png).is_file() or not Path(meta_path).is_file():
            raise FetchError("internal_error", "Screenshot subprocess produced no output")

        try:
            png = Path(out_png).read_bytes()
            meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
            width = int(meta.get("width") or 0)
            height = int(meta.get("height") or 0)
            status_code = int(meta.get("status_code") or 200)
        except (OSError, ValueError) as exc:
            # json.JSONDecodeError subclasses ValueError; OSError covers reads.
            raise FetchError(
                "internal_error", f"Invalid screenshot subprocess metadata: {exc}"
            ) from exc
        return VisualCapture(
            png_bytes=png,
            ahash=str(meta.get("ahash") or average_hash(png)),
            sha256=str(meta.get("sha256") or hashlib.sha256(png).hexdigest()),
            width=width,
            height=height,
            phash=str(meta.get("phash") or ""),
            html=meta.get("html") if isinstance(meta.get("html"), str) else None,
            final_url=meta.get("final_url") if isinstance(meta.get("final_url"), str) else None,
            status_code=status_code,
        )


def capture_screenshot(
    url: str,
    *,
    timeout_seconds: int = 45,
    full_page: bool = True,
    clip_selector: str | None = None,
    wait_selector: str | None = None,
    ignore_selectors: list[str] | None = None,
    allow_public_assets: bool = False,
    extract_html: bool = False,
    max_height_px: int | None = None,
) -> VisualCapture:
    """Capture page screenshot via Playwright.

    By default runs in a **subprocess** so Dramatiq worker threads/processes
    never share Playwright's driver pipes (Windows ``EBADF`` / errno 9).

    Set ``WEB_OBSERVER_PLAYWRIGHT_CHILD=1`` (or call from playwright_job) to run
    inline. Set ``WEB_OBSERVER_PLAYWRIGHT_INLINE=1`` to force inline always.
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
    if force_inline or is_child:
        return _capture_screenshot_inline(
            url,
            timeout_seconds=timeout_seconds,
            full_page=full_page,
            clip_selector=clip_selector,
            wait_selector=wait_selector,
            ignore_selectors=ignore_selectors,
            allow_public_assets=allow_public_assets,
            extract_html=extract_html,
            max_height_px=max_height_px,
        )
    return _capture_screenshot_subprocess(
        url,
        timeout_seconds=timeout_seconds,
        full_page=full_page,
        clip_selector=clip_selector,
        wait_selector=wait_selector,
        ignore_selectors=ignore_selectors,
        allow_public_assets=allow_public_assets,
        extract_html=extract_html,
        max_height_px=max_height_px,
    )


def _capture_from_png(
    png: bytes,
    *,
    html: str | None = None,
    final_url: str | None = None,
    status_code: int = 200,
) -> VisualCapture:
    """Build a VisualCapture with hashes from already-captured PNG bytes."""
    ahash = average_hash(png)
    sha = hashlib.sha256(png).hexdigest()
    try:
        phash = perceptual_hash(png)
    except Exception as phash_exc:  # noqa: BLE001 - degrade to aHash
        logger.warning("phash_failed error=%s", phash_exc)
        phash = ""
    width, height = 0, 0
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png)) as im:
            width, height = im.size
    except Exception as dim_exc:  # noqa: BLE001 - dimensions are metadata
        logger.debug("image_dimensions_unavailable error=%s", dim_exc)
    return VisualCapture(
        png_bytes=png,
        ahash=ahash,
        sha256=sha,
        width=width,
        height=height,
        phash=phash,
        html=html,
        final_url=final_url,
        status_code=status_code,
    )


def capture_with_provider_fallback(
    url: str,
    *,
    timeout_seconds: int = 45,
    full_page: bool = True,
    clip_selector: str | None = None,
    wait_selector: str | None = None,
    ignore_selectors: list[str] | None = None,
    allow_public_assets: bool = False,
    extract_html: bool = False,
    max_height_px: int | None = None,
) -> VisualCapture:
    """Capture locally via Playwright, falling back to Context.dev on failure."""
    try:
        return capture_screenshot(
            url,
            timeout_seconds=timeout_seconds,
            full_page=full_page,
            clip_selector=clip_selector,
            wait_selector=wait_selector,
            ignore_selectors=ignore_selectors,
            allow_public_assets=allow_public_assets,
            extract_html=extract_html,
            max_height_px=max_height_px,
        )
    except FetchError as exc:
        # A missing clip selector is a content/selector outcome ("region
        # missing"), not a transient block — do not burn provider credits on it.
        if exc.code == "clip_selector_not_found":
            raise
        from app.services import context_dev

        if not context_dev.is_configured():
            raise
        try:
            png = context_dev.scrape_screenshot_png(
                url,
                timeout_seconds=timeout_seconds,
                clip_selector=clip_selector,
                full_page=full_page,
            )
        except Exception as provider_exc:  # noqa: BLE001 - never mask the original
            logger.warning("visual_provider_fallback_failed url=%s error=%s", url, provider_exc)
            raise exc from provider_exc
        logger.info("visual_provider_fallback_used url=%s bytes=%s", url, len(png))
        return _capture_from_png(png)


def visual_to_fetch_result(capture: VisualCapture, *, url: str) -> FetchResult:
    """Represent visual capture as FetchResult for pipeline (normalized = hashes)."""
    normalized = (
        f"ahash:{capture.ahash}\n"
        f"phash:{capture.phash}\n"
        f"sha256:{capture.sha256}\n"
        f"size:{capture.width}x{capture.height}"
    )
    return FetchResult(
        final_url=capture.final_url or url,
        status_code=int(getattr(capture, "status_code", 200) or 200),
        content=capture.png_bytes,
        text=normalized,
        content_type="image/png",
        latency_ms=0,
    )


def _parse_hash(text: str, key: str) -> str:
    """Extract a hash value from a normalized visual snapshot blob."""
    for line in (text or "").splitlines():
        if line.startswith(f"{key}:"):
            return line.split(":", 1)[1].strip()
    return ""


def visual_diff_summary(
    prev_text: str,
    new_text: str,
    *,
    threshold: int = 5,
    phash_threshold: int | None = None,
) -> tuple[str, str]:
    """Return (summary, text_diff) for visual hashes stored in normalized_text.

    The pHash (DCT) digest is compared when both snapshots carry one; the
    legacy aHash is only used as a fallback for snapshots taken before pHash
    existed.  ``threshold`` applies to the aHash path, ``phash_threshold`` to
    the pHash path (defaults to the configured value).
    """

    def _parse_ahash(t: str) -> str:
        return _parse_hash(t, "ahash") or (t or "").strip()

    pa, na = _parse_ahash(prev_text), _parse_ahash(new_text)
    pp, np_ = _parse_hash(prev_text, "phash"), _parse_hash(new_text, "phash")

    used = "ahash"
    if pp and np_:
        pa, na = pp, np_
        used = "phash"
        if phash_threshold is None:
            from app.config import get_settings

            # getattr with a default: a worker process still running an older
            # config module must not crash the check.
            phash_threshold = int(getattr(get_settings(), "visual_phash_threshold", 8))
        active_threshold = phash_threshold
    else:
        active_threshold = threshold

    try:
        dist = hamming_distance_hex(pa, na) if pa and na else None
    except ValueError:
        # Corrupt / non-hex digest: never silently call it "unchanged".
        dist = None

    if dist is None:
        summary = f"Visual change detected ({used} unreadable – treated as changed)"
        diff = (
            f"previous {used}: {pa or '(unreadable)'}\n"
            f"new {used}:      {na or '(unreadable)'}\n"
            "distance:       unknown\n"
        )
        return summary, diff

    similar = dist <= active_threshold
    if similar:
        summary = f"Visual similar ({used} distance={dist})"
    else:
        summary = f"Visual change detected ({used} distance={dist}, threshold={active_threshold})"
    diff = (
        f"previous {used}: {pa}\n"
        f"new {used}:      {na}\n"
        f"distance:       {dist}\n"
        f"threshold:      {active_threshold}\n"
    )
    return summary, diff
