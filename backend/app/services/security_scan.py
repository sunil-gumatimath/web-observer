"""Cloudflare URL Scanner monitor fetch (Phase 9 ``security_scan`` mode).

Renders the target URL on Cloudflare's edge machinery and turns the stable,
security-relevant facts of the scan into a deterministic, line-oriented
"digest" text. Because that text is one fact per line and the mode is in
``LIST_DIFF_MODES``, the existing item-diff pipeline reports exactly which
security facts changed (verdict flip, tech-stack drift, certificate change).

Free tier notes (verified 2026-10-21):
- The free URL Scanner plan allows ~8,000 scanned URLs/month at 1 new scan
  every 10 seconds — the schema-level minimum interval (15 min) is safe for
  solo use; no extra enforcement here.
- Empty ``CLOUDFLARE_URLSCANNER_TOKEN`` = mode errors cleanly at check time
  (fail open per repo convention: no token, no scan, no crash).
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from app.config import get_settings
from app.security.ssrf import SSRFError, validate_url_for_fetch
from app.services.fetcher import FetchError, FetchResult

logger = logging.getLogger(__name__)

CF_API_BASE = "https://api.cloudflare.com/client/v4"

# URL Scanner takes a few seconds to render; poll patiently but bound it.
_POLL_INTERVAL_SECONDS = 4.0
_SUBMIT_TIMEOUT_SECONDS = 20.0
# run_http_check has a 120s time_limit. Worst case is submit (20s) + polling
# plus one in-flight result GET (20s), so cap polling well below 120s.
_MAX_POLL_SECONDS = 75.0
_MAX_SCAN_JSON_BYTES = 10_000_000
_FINISHED_SCAN_STATUSES = frozenset(
    {"", "finished", "complete", "completed", "done", "succeeded", "success"}
)


def _sort_key(value: str) -> str:
    return value.lower()


def _clean(value: object) -> str:
    """Collapse internal whitespace/newlines so fields cannot inject digest lines."""
    return " ".join(str(value or "").split())


def scan_digest_text(result: dict[str, Any]) -> str:
    """Stable one-fact-per-line text extracted from a URL Scanner result.

    Only security-relevant, quasi-stable facts go in — volatile counters
    (cookie counts, link counts, performance metrics) are deliberately
    excluded so an unchanged page does not alert on noise.
    """
    lines: list[str] = []

    verdicts = result.get("verdicts") or {}
    overall = verdicts.get("overall") or {}
    if not isinstance(overall, dict) or not isinstance(overall.get("malicious"), bool):
        raise UrlScannerError(
            "scan_incomplete",
            "URL Scanner result is missing the overall malicious verdict",
        )
    lines.append(f"malicious={str(overall['malicious']).lower()}")
    categories = ",".join(sorted(_clean(c) for c in overall.get("categories") or [] if _clean(c)))
    lines.append(f"categories={categories}")
    tags = ",".join(sorted(_clean(t) for t in overall.get("tags") or [] if _clean(t)))
    lines.append(f"tags={tags}")

    task = result.get("task") or {}
    # Only finished scans are digested, and the API may or may not echo a
    # status field (and in which case), so don't let it flip the digest.
    lines.append("task.status=finished")
    lines.append(f"task.apexDomain={_clean(task.get('apexDomain'))}")

    lists = result.get("lists") or {}
    # Certificates are objects ({issuer, subjectName, validFrom, validTo}).
    # Validity dates are excluded: routine renewals would alert on noise.
    cert_facts: set[str] = set()
    for cert in lists.get("certificates") or []:
        if isinstance(cert, dict):
            subject = _clean(cert.get("subjectName"))
            issuer = _clean(cert.get("issuer"))
            if subject or issuer:
                # The live API often returns an empty issuer; omit it then.
                suffix = f" issuer={issuer}" if issuer else ""
                cert_facts.add(f"certificate={subject}{suffix}")
        elif cert:
            cleaned_cert = _clean(cert)
            if cleaned_cert:
                cert_facts.add(f"certificate={cleaned_cert}")
    lines.extend(sorted(cert_facts, key=_sort_key))
    servers = {f"server={_clean(s)}" for s in lists.get("servers") or [] if _clean(s)}
    lines.extend(sorted(servers, key=_sort_key))
    asns = {f"asn={_clean(a)}" for a in lists.get("asns") or [] if _clean(a)}
    lines.extend(sorted(asns, key=_sort_key))

    # Detected technologies: meta.processors.wappa.data[] rows, one per app
    # ({app, categories, confidence, confidenceTotal, icon, website}).
    # Confidence is volatile, so only the app name is a fact.
    wappa = ((result.get("meta") or {}).get("processors") or {}).get("wappa") or {}
    tech_facts: set[str] = set()
    for row in wappa.get("data") or []:
        if isinstance(row, dict):
            app_name = _clean(row.get("app"))
            if app_name:
                tech_facts.add(f"tech={app_name}")
    lines.extend(sorted(tech_facts, key=_sort_key))

    return "".join(f"{line}\n" for line in lines)


class UrlScannerError(FetchError):
    """Any URL Scanner failure; rides on FetchError's (code, message) shape."""


def _scan_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    }


def _read_stream_bounded(response: httpx.Response, *, max_bytes: int, context: str) -> bytes:
    cl = response.headers.get("content-length")
    if cl and cl.strip().isascii() and cl.strip().isdigit() and int(cl.strip()) > max_bytes:
        raise UrlScannerError("scan_error", f"URL Scanner {context} response exceeded size cap")
    content_encoding = (response.headers.get("content-encoding") or "").strip().lower()
    use_raw = content_encoding not in ("", "identity")
    chunks: list[bytes] = []
    total = 0
    iterator = response.iter_raw() if use_raw else response.iter_bytes()
    for chunk in iterator:
        total += len(chunk)
        if total > max_bytes:
            raise UrlScannerError("scan_error", f"URL Scanner {context} response exceeded size cap")
        chunks.append(chunk)
    raw = b"".join(chunks)
    if use_raw:
        from app.services.fetcher import _decompress_bounded

        try:
            return _decompress_bounded(
                raw,
                content_encoding,
                max_response_bytes=max_bytes,
                status_code=response.status_code,
            )
        except FetchError as exc:
            raise UrlScannerError(
                "scan_error", f"URL Scanner {context} response failed to decode: {exc.message}"
            ) from exc
    return raw


def _request_bounded(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    max_bytes: int,
    context: str,
    **kwargs: Any,
) -> tuple[int, bytes]:
    """Perform *method* streaming when supported so oversized bodies abort early."""
    if hasattr(type(client), "stream") and callable(type(client).stream):
        with client.stream(method, url, **kwargs) as response:
            status_code = response.status_code
            if status_code == 404:
                return status_code, b""
            limit = max_bytes if status_code == 200 else 4096
            body = _read_stream_bounded(response, max_bytes=limit, context=context)
            return status_code, body
    response = getattr(client, method.lower())(url, **kwargs)
    status_code = response.status_code
    if status_code == 404:
        return status_code, b""
    cl = response.headers.get("content-length")
    if isinstance(cl, str) and cl.isascii() and cl.isdigit() and int(cl) > max_bytes:
        raise UrlScannerError("scan_error", f"URL Scanner {context} response exceeded size cap")
    raw = response.content
    if not isinstance(raw, (bytes, bytearray)):
        import json as _json

        return status_code, _json.dumps(response.json()).encode("utf-8")
    if len(raw) > max_bytes:
        raise UrlScannerError("scan_error", f"URL Scanner {context} response exceeded size cap")
    return status_code, bytes(raw)


def _submit_scan(
    client: httpx.Client,
    account_id: str,
    token: str,
    url: str,
) -> str:
    status_code, raw = _request_bounded(
        client,
        "POST",
        f"{CF_API_BASE}/accounts/{account_id}/urlscanner/v2/scan",
        max_bytes=_MAX_SCAN_JSON_BYTES,
        context="submit",
        headers=_scan_headers(token),
        json={"url": url, "visibility": "unlisted"},
        timeout=_SUBMIT_TIMEOUT_SECONDS,
    )
    if status_code != 200:
        raise UrlScannerError(
            "scan_error",
            f"URL Scanner submit returned {status_code}: {raw.decode('utf-8', errors='replace')[:200]}",
        )
    import json as _json

    try:
        payload = _json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise UrlScannerError("scan_error", "URL Scanner submit returned invalid JSON") from exc
    scan_uuid = str((payload or {}).get("uuid") or "").strip()
    if not scan_uuid:
        raise UrlScannerError("scan_error", "URL Scanner submit returned no scan id")
    import uuid as _uuid

    try:
        scan_uuid = str(_uuid.UUID(scan_uuid))
    except ValueError as exc:
        raise UrlScannerError("scan_error", "URL Scanner submit returned invalid scan id") from exc
    return scan_uuid


def _poll_result(
    client: httpx.Client,
    account_id: str,
    token: str,
    scan_uuid: str,
    deadline_seconds: float,
) -> dict[str, Any]:
    started = time.perf_counter()
    while True:
        status_code, raw_result = _request_bounded(
            client,
            "GET",
            f"{CF_API_BASE}/accounts/{account_id}/urlscanner/v2/result/{scan_uuid}",
            max_bytes=_MAX_SCAN_JSON_BYTES,
            context="result",
            headers=_scan_headers(token),
            timeout=_SUBMIT_TIMEOUT_SECONDS,
        )
        if status_code == 404:
            # Result not materialized yet — keep polling until the deadline.
            result = None
        elif status_code != 200:
            raise UrlScannerError(
                "scan_error",
                f"URL Scanner result fetch returned {status_code}",
            )
        else:
            import json as _json

            try:
                result = _json.loads(raw_result)
            except Exception as exc:  # noqa: BLE001
                raise UrlScannerError(
                    "scan_error", "URL Scanner result returned invalid JSON"
                ) from exc
        if result is not None:
            # Per Cloudflare's docs the result endpoint answers 404 while the
            # scan runs and 200 once it is done. A status field is optional,
            # so only honour it when present, case-insensitively.
            task = (result or {}).get("task") or {}
            status = str(task.get("status") or "").lower()
            if status in ("failed", "aborted", "rejected", "error"):
                # A distinct code so run history can tell "the Scanner refused
                # or aborted this target" apart from a transient API/transport
                # failure (scan_error) — the status itself is only in the message.
                raise UrlScannerError("scan_rejected", f"URL Scanner ended with status {status}")
            if task.get("success") is False:
                # Cloudflare explains why in task.errors, e.g. code 5021
                # "hostname was recently scanned" — surface it under its own
                # code so it is filterable, not just readable in the message.
                reasons = "; ".join(
                    str(e.get("message") or e.get("name") or e)
                    for e in task.get("errors") or []
                    if isinstance(e, dict)
                )
                raise UrlScannerError(
                    "scan_task_error",
                    "URL Scanner reported an unsuccessful scan"
                    + (f": {reasons}" if reasons else ""),
                )
            if status in _FINISHED_SCAN_STATUSES:
                return result
        remaining = deadline_seconds - (time.perf_counter() - started)
        if remaining <= 0:
            raise UrlScannerError("read_timeout", "URL Scanner result did not finish in time")
        time.sleep(min(_POLL_INTERVAL_SECONDS, remaining))


def scanner_ok() -> tuple[str, str] | None:
    """Return ``(account_id, token)`` when the integration is configured."""
    settings = get_settings()
    account_id = (settings.cloudflare_account_id or "").strip()
    token = (settings.cloudflare_urlscanner_token or "").strip()
    if not account_id or not token:
        return None
    return account_id, token


def _poll_deadline_seconds(timeout_seconds: int) -> float:
    """Poll deadline that cannot outlive the HTTP worker's 120s time limit."""
    return float(min(max(30, int(timeout_seconds)), _MAX_POLL_SECONDS))


def scan_url(
    url: str,
    *,
    timeout_seconds: int,
    max_response_bytes: int,
) -> FetchResult:
    """Run one URL Scanner scan and return the security digest as text."""
    config = scanner_ok()
    if config is None:
        raise UrlScannerError(
            "scan_not_configured",
            "CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_URLSCANNER_TOKEN are not set; "
            "security_scan checks need a free Cloudflare API token "
            "(My Profile -> API Tokens -> Account > URL Scanner > Edit).",
        )
    account_id, token = config

    # The Scanner renders on Cloudflare's edge, but the URL still goes through
    # the same SSRF validation the local paths apply (defense in depth).
    try:
        validated = validate_url_for_fetch(url, resolve_dns=True)
    except SSRFError as exc:
        raise UrlScannerError(exc.code, str(exc)) from exc

    started = time.perf_counter()
    try:
        with httpx.Client(trust_env=False) as client:
            scan_uuid = _submit_scan(client, account_id, token, validated.url)
            result = _poll_result(
                client,
                account_id,
                token,
                scan_uuid,
                _poll_deadline_seconds(timeout_seconds),
            )
    except UrlScannerError:
        raise
    except Exception as exc:  # noqa: BLE001 - transport/config failures
        raise UrlScannerError("internal_error", f"URL Scanner request failed: {exc}") from exc

    text = scan_digest_text(result)
    content = text.encode("utf-8")
    if len(content) > max_response_bytes:
        raise UrlScannerError(
            "response_too_large",
            f"Security digest size {len(content)} exceeds limit {max_response_bytes}",
        )
    raw_report_url = str((result.get("task") or {}).get("reportURL") or "").strip()
    report_url = (
        raw_report_url
        if raw_report_url.lower().startswith(("https://", "http://"))
        else validated.url
    )
    return FetchResult(
        final_url=report_url,
        status_code=200,
        content=content,
        text=text,
        content_type="text/plain; charset=utf-8",
        latency_ms=round((time.perf_counter() - started) * 1000),
    )
