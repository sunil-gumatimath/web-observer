"""Isolated Playwright CLI jobs.

Run as a fresh process so Dramatiq/Windows cannot share broken pipes with
the Playwright driver (common cause of ``[Errno 9] Bad file descriptor``).
"""

from __future__ import annotations

import argparse
import json
import os
import sys


def _write_error_json(exc: Exception) -> None:
    from app.security.ssrf import SSRFError
    from app.services.fetcher import FetchError

    if isinstance(exc, FetchError):
        payload: dict[str, object] = {
            "ok": False,
            "error_code": exc.code,
            "error": str(exc),
        }
        if exc.http_status is not None:
            payload["http_status"] = exc.http_status
    elif isinstance(exc, SSRFError):
        payload = {"ok": False, "error_code": exc.code, "error": str(exc)}
    else:
        payload = {"ok": False, "error_code": "internal_error", "error": str(exc)}
    sys.stderr.write(json.dumps(payload) + "\n")


def _cmd_screenshot(args: argparse.Namespace) -> int:
    # Mark child so visual.capture_screenshot runs inline (no nested subprocess).
    os.environ["WEB_OBSERVER_PLAYWRIGHT_CHILD"] = "1"
    from app.services.visual import capture_screenshot

    try:
        capture = capture_screenshot(
            args.url,
            timeout_seconds=args.timeout,
            full_page=args.full_page,
            clip_selector=args.clip_selector or None,
            wait_selector=getattr(args, "wait_selector", None) or None,
            ignore_selectors=getattr(args, "ignore_selector", None) or None,
            allow_public_assets=args.allow_public_assets,
            extract_html=args.extract_html,
            max_height_px=args.max_height,
        )
    except Exception as exc:  # noqa: BLE001
        _write_error_json(exc)
        return 1

    with open(args.out, "wb") as f:
        f.write(capture.png_bytes)
    meta = {
        "ok": True,
        "ahash": capture.ahash,
        "phash": capture.phash,
        "sha256": capture.sha256,
        "width": capture.width,
        "height": capture.height,
        "status_code": getattr(capture, "status_code", 200),
        "png_path": args.out,
    }
    if capture.html is not None:
        meta["html"] = capture.html
    if capture.final_url is not None:
        meta["final_url"] = capture.final_url
    with open(args.meta, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    return 0


def _cmd_fetch(args: argparse.Namespace) -> int:
    os.environ["WEB_OBSERVER_PLAYWRIGHT_CHILD"] = "1"
    from app.services.browser_fetch import fetch_url_browser

    try:
        result = fetch_url_browser(
            args.url,
            timeout_seconds=args.timeout,
            max_response_bytes=args.max_bytes,
            wait_selector=args.wait_selector or None,
        )
    except Exception as exc:  # noqa: BLE001
        _write_error_json(exc)
        return 1

    with open(args.out, "wb") as f:
        f.write(result.content)
    meta = {
        "ok": True,
        "final_url": result.final_url,
        "status_code": result.status_code,
        "content_type": result.content_type,
        "latency_ms": result.latency_ms,
        "text_encoding": "utf-8",
    }
    with open(args.meta, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    # HTML text is in content bytes; parent re-decodes
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="playwright_job")
    sub = parser.add_subparsers(dest="command", required=True)

    shot = sub.add_parser("screenshot", help="Capture a page screenshot")
    shot.add_argument("--url", required=True)
    shot.add_argument("--out", required=True, help="PNG output path")
    shot.add_argument("--meta", required=True, help="JSON metadata path")
    shot.add_argument("--timeout", type=int, default=45)
    shot.add_argument("--full-page", action=argparse.BooleanOptionalAction, default=True)
    shot.add_argument("--clip-selector", default="")
    shot.add_argument("--wait-selector", default="")
    shot.add_argument("--ignore-selector", action="append", default=[])
    shot.add_argument("--allow-public-assets", action="store_true", default=False)
    shot.add_argument("--extract-html", action="store_true", default=False)
    shot.add_argument("--max-height", type=int, default=None)
    shot.set_defaults(func=_cmd_screenshot)

    fetch = sub.add_parser("fetch", help="JS-rendered page fetch")
    fetch.add_argument("--url", required=True)
    fetch.add_argument("--out", required=True, help="Body output path")
    fetch.add_argument("--meta", required=True, help="JSON metadata path")
    fetch.add_argument("--timeout", type=int, default=45)
    fetch.add_argument("--max-bytes", type=int, default=5_000_000)
    fetch.add_argument("--wait-selector", default="")
    fetch.set_defaults(func=_cmd_fetch)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
