"""Bulk monitor import from JSON list or CSV rows."""

from __future__ import annotations

import csv
import io
import itertools
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Monitor, MonitorConfigVersion, Workspace
from app.models.entities import MONITOR_MODES, PLAIN_HTTP_MODES
from app.schemas import (
    _MAX_REQUEST_BODY_LEN,
    _POST_DISALLOWED_MODES,
    MAX_SELECTOR_LEN,
    MAX_URL_LEN,
    _clean_http_method,
    _validate_alert_config,
    _validate_regex_patterns,
    _validate_selector_list,
    _validate_timezone,
    normalize_tags,
    validate_json_wildcard_numeric_rules,
)
from app.security.ssrf import SSRFError, validate_url_for_fetch
from app.services.plans import assert_can_create_monitor, get_plan

MAX_IMPORT_ROWS = 2_000
MAX_IMPORT_ERRORS = 100
MAX_CSV_COLUMNS = 64
MAX_CSV_CELL_CHARS = 65_536
MAX_JSON_DEPTH = 32
_DNS_VALIDATION_TIMEOUT_SECONDS = 30.0


@dataclass
class ImportResult:
    created: list[str] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)


def _record_error(result: ImportResult, idx: int, error: str) -> None:
    if len(result.errors) < MAX_IMPORT_ERRORS:
        result.errors.append({"row": str(idx), "error": error})


_MIN_INTERVAL_MINUTES = 1
_MAX_INTERVAL_MINUTES = 525_600


def _safe_int(value: Any, default: int) -> int:
    """Parse and range-check spreadsheet-provided interval values."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("schedule_interval_minutes must be an integer")
    try:
        interval = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("schedule_interval_minutes must be an integer") from exc
    if not (_MIN_INTERVAL_MINUTES <= interval <= _MAX_INTERVAL_MINUTES):
        raise ValueError(
            f"schedule_interval_minutes must be between {_MIN_INTERVAL_MINUTES} and {_MAX_INTERVAL_MINUTES}"
        )
    return interval


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "false").strip().lower() in ("1", "true", "yes")


def _exceeds_json_depth(raw: str, max_depth: int = MAX_JSON_DEPTH) -> bool:
    depth = 0
    in_string = False
    escaped = False
    for ch in raw:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return True
        elif ch in "}]":
            depth = max(0, depth - 1)
    return False


def _parse_json_cell(raw: Any, expected_type: type, error_message: str) -> Any:
    """Coerce blank strings to None and parse JSON-serialized CSV cells."""
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        if len(stripped) > MAX_CSV_CELL_CHARS or _exceeds_json_depth(stripped):
            raise ValueError(error_message)
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ValueError(error_message) from exc
        raw = parsed
    if raw is not None and not isinstance(raw, expected_type):
        raise ValueError(error_message)
    return raw


def _normalize_optional_text(value: Any, *, max_len: int = 2000) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:max_len] if text else None


def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    # accept snake or common aliases
    out = {k.strip().lower(): v for k, v in row.items() if k is not None}
    mode = str(out.get("mode") or "page_content").strip()
    default_interval = 1440 if mode == "product_price" else 60
    raw_interval = out.get("schedule_interval_minutes")
    if raw_interval is None or (isinstance(raw_interval, str) and not raw_interval.strip()):
        raw_interval = out.get("interval")
    if raw_interval is None or (isinstance(raw_interval, str) and not raw_interval.strip()):
        interval = default_interval
    else:
        interval = _safe_int(raw_interval, default_interval)

    raw_tz = out.get("timezone")
    tz = str(raw_tz).strip() if raw_tz is not None and str(raw_tz).strip() else "UTC"

    raw_method = out.get("http_method")
    http_method: Any = (
        "GET"
        if raw_method is None or (isinstance(raw_method, str) and not raw_method.strip())
        else raw_method
    )
    raw_body = out.get("request_body")
    if raw_body is None or raw_body == "":
        req_body: str | None = None
    elif isinstance(raw_body, str):
        req_body = raw_body
    elif isinstance(raw_body, (dict, list)):
        req_body = json.dumps(raw_body)
    else:
        raise ValueError("request_body must be a string, object, or array")

    return {
        "name": str(out.get("name") or out.get("title") or "").strip(),
        "url": str(out.get("url") or out.get("link") or "").strip(),
        "mode": mode,
        "css_selector": (
            (str(out["css_selector"]).strip() if out.get("css_selector") else None)
            or (str(out["selector"]).strip() if out.get("selector") else None)
            or (str(out["path"]).strip() if out.get("path") else None)
        ),
        "wait_selector": _normalize_optional_text(out.get("wait_selector")),
        "schedule_interval_minutes": interval,
        "timezone": tz,
        "js_required": _parse_bool(out.get("js_required")),
        "screenshots_enabled": _parse_bool(out.get("screenshots_enabled")),
        "http_method": http_method,
        "request_body": req_body,
        "watch_note": _normalize_optional_text(out.get("watch_note")),
        "semantic_trigger": _normalize_optional_text(out.get("semantic_trigger")),
        "tags": out.get("tags"),
        "ignore_selectors": out.get("ignore_selectors"),
        "ignore_regexes": out.get("ignore_regexes"),
        "alert_config": out.get("alert_config"),
    }


def parse_csv(text: str, *, max_rows: int = MAX_IMPORT_ROWS) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    fieldnames = reader.fieldnames or []
    if len(fieldnames) > MAX_CSV_COLUMNS:
        raise ValueError(f"CSV import exceeds maximum of {MAX_CSV_COLUMNS} columns")
    try:
        rows = [dict(r) for r in itertools.islice(reader, max_rows + 1)]
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV format: {exc}") from exc
    if len(rows) > max_rows:
        raise ValueError(f"CSV import exceeds maximum of {max_rows} rows")
    for r in rows:
        extra = r.get(None)
        if isinstance(extra, list):
            if len(fieldnames) + len(extra) > MAX_CSV_COLUMNS:
                raise ValueError(f"CSV import exceeds maximum of {MAX_CSV_COLUMNS} columns")
            if any(isinstance(item, str) and len(item) > MAX_CSV_CELL_CHARS for item in extra):
                raise ValueError(f"CSV cell exceeds maximum of {MAX_CSV_CELL_CHARS} characters")
        for key, val in list(r.items()):
            if isinstance(val, str) and len(val) > MAX_CSV_CELL_CHARS:
                raise ValueError(f"CSV cell exceeds maximum of {MAX_CSV_CELL_CHARS} characters")
            if key and key.strip().lower() == "request_body" and isinstance(val, str):
                s = val.strip()
                if s.startswith('"'):
                    try:
                        decoded = json.loads(s)
                        if isinstance(decoded, str):
                            r[key] = decoded
                    except (json.JSONDecodeError, RecursionError):
                        pass
    return rows


def import_monitors(
    db: Session,
    workspace: Workspace,
    rows: list[dict[str, Any]],
) -> ImportResult:
    if len(rows) > MAX_IMPORT_ROWS:
        raise ValueError(f"Bulk import exceeds maximum of {MAX_IMPORT_ROWS} rows")
    settings = get_settings()
    plan = get_plan(workspace)
    result = ImportResult()
    existing_url_list = list(
        db.scalars(select(Monitor.url).where(Monitor.workspace_id == workspace.id)).all()
    )
    existing_count = len(existing_url_list)
    existing_urls = set(existing_url_list)

    # Pre-validate candidate non-readme URLs concurrently so large imports do not
    # pay sequential DNS resolution latency row-by-row.
    candidate_urls: list[str] = []
    seen_candidates: set[str] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        norm_keys = {str(k).strip().lower(): v for k, v in raw.items() if k is not None}
        raw_url = str(norm_keys.get("url") or norm_keys.get("link") or "").strip()
        raw_mode = str(norm_keys.get("mode") or "page_content").strip().lower()
        if (
            raw_url
            and len(raw_url) <= MAX_URL_LEN
            and raw_mode != "readme"
            and raw_url not in existing_urls
            and raw_url not in seen_candidates
        ):
            seen_candidates.add(raw_url)
            candidate_urls.append(raw_url)

    url_validation_cache: dict[str, str | None] = {}
    quota_checked = False
    max_monitors = getattr(plan, "max_monitors", None)
    has_capacity = max_monitors is None or existing_count < max_monitors
    if candidate_urls and has_capacity:
        import time as _time
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _check_url(u: str) -> tuple[str, str | None]:
            try:
                validate_url_for_fetch(u, resolve_dns=True)
                return u, None
            except SSRFError as exc:
                return u, str(exc)

        # Bound DNS resolution to the deadline; do not fall back to
        # sequential blocking getaddrinfo() for uncached rows after timeout.
        deadline = _time.monotonic() + _DNS_VALIDATION_TIMEOUT_SECONDS
        pool = ThreadPoolExecutor(max_workers=min(16, len(candidate_urls)))
        timed_out = False
        try:
            futures = {pool.submit(_check_url, u): u for u in candidate_urls}
            try:
                for fut in as_completed(futures, timeout=max(0.0, deadline - _time.monotonic())):
                    if _time.monotonic() > deadline:
                        timed_out = True
                        break
                    try:
                        u, err = fut.result(timeout=max(0.1, deadline - _time.monotonic()))
                        url_validation_cache[u] = err
                    except Exception:  # noqa: BLE001
                        url_validation_cache[futures[fut]] = "dns_error: DNS validation timed out"
            except TimeoutError:
                timed_out = True
            if timed_out:
                for u in futures.values():
                    url_validation_cache.setdefault(u, "dns_error: DNS validation timed out")
        finally:
            pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    pending_versions: list[MonitorConfigVersion] = []
    for idx, raw in enumerate(rows):
        try:
            row = _normalize_row(raw)
        except Exception as exc:  # noqa: BLE001
            _record_error(result, idx, f"invalid row: {exc}")
            continue

        if not row["name"] or not row["url"]:
            _record_error(result, idx, "name and url required")
            continue
        if row["url"] in existing_urls:
            result.skipped.append({"row": str(idx), "reason": "duplicate url", "url": row["url"]})
            continue
        # Same DoS-boundary caps MonitorCreate/MonitorUpdate enforce at the
        # schema layer; the ORM path here bypasses Pydantic, so re-check.
        if len(row["url"]) > MAX_URL_LEN:
            _record_error(result, idx, f"url longer than {MAX_URL_LEN}")
            continue
        css_sel = row.get("css_selector")
        if css_sel and len(css_sel) > MAX_SELECTOR_LEN:
            _record_error(result, idx, f"css_selector longer than {MAX_SELECTOR_LEN}")
            continue
        wait_sel = row.get("wait_selector")
        if wait_sel and (
            len(wait_sel) > MAX_SELECTOR_LEN or any(ch in wait_sel for ch in ("\r", "\n", "\x00"))
        ):
            _record_error(result, idx, f"wait_selector invalid or longer than {MAX_SELECTOR_LEN}")
            continue
        try:
            row["timezone"] = _validate_timezone(row["timezone"])
            raw_sel = _parse_json_cell(
                row.get("ignore_selectors"), list, "ignore_selectors must be a list of strings"
            )
            raw_rx = _parse_json_cell(
                row.get("ignore_regexes"), list, "ignore_regexes must be a list of strings"
            )
            raw_alert = _parse_json_cell(
                row.get("alert_config"), dict, "alert_config must be an object"
            )
            raw_tags = row.get("tags")
            if isinstance(raw_tags, str):
                stripped_tags = raw_tags.strip()
                if not stripped_tags:
                    raw_tags = None
                elif stripped_tags.startswith("["):
                    raw_tags = _parse_json_cell(
                        stripped_tags, list, "tags must be a list of strings"
                    )
                else:
                    raw_tags = [t for t in raw_tags.split(",") if t.strip()]
            if raw_tags is not None and not isinstance(raw_tags, list):
                raise ValueError("tags must be a list of strings")
            row["tags"] = normalize_tags(raw_tags)
            row["ignore_selectors"] = _validate_selector_list(raw_sel)
            row["ignore_regexes"] = _validate_regex_patterns(raw_rx)
            row["alert_config"] = _validate_alert_config(raw_alert)
            row["http_method"] = _clean_http_method(row.get("http_method"))
            row_body = row.get("request_body")
            if row_body is not None:
                if len(row_body) > _MAX_REQUEST_BODY_LEN:
                    raise ValueError(f"request_body longer than {_MAX_REQUEST_BODY_LEN} characters")
                if row["http_method"] != "POST":
                    raise ValueError("request_body requires http_method='POST'")
        except (ValueError, TypeError) as exc:
            _record_error(result, idx, str(exc))
            continue
        if row["schedule_interval_minutes"] < plan.min_interval_minutes:
            _record_error(
                result,
                idx,
                f"interval must be >= {plan.min_interval_minutes} for plan {plan.name}",
            )
            continue

        # Validate the mode first — it decides how the URL is interpreted
        # (readme URLs are GitHub repos, not fetchable URLs).
        #
        # Validate against the shared MONITOR_MODES constant (single source
        # of truth on MonitorMode) instead of an inline tuple. An unknown mode
        # is an error, not a silent downgrade — silently creating a
        # "page_content" monitor would hide the typo from the user.
        mode = row["mode"]
        if mode not in MONITOR_MODES:
            _record_error(
                result,
                idx,
                f"unknown mode '{mode}' (expected one of {', '.join(MONITOR_MODES)})",
            )
            continue
        if mode in ("list_items", "json_field") and not row["css_selector"]:
            _record_error(
                result,
                idx,
                f"{mode} mode requires a css_selector"
                + (" (a JSON path like $.data.price)" if mode == "json_field" else ""),
            )
            continue
        if mode in PLAIN_HTTP_MODES and row["js_required"]:
            # These modes fetch over plain HTTP; routing them through the
            # browser worker would snapshot the rendered page, not the
            # sitemap / feed / README.
            _record_error(result, idx, f"{mode} mode does not support js_required")
            continue
        js_required = row["js_required"]
        if mode == "visual":
            # Visual monitors always need the browser worker and a screenshot
            # on alerts (mirrors MonitorCreate).
            js_required = True
            screenshots_enabled = True
        else:
            screenshots_enabled = bool(row.get("screenshots_enabled", False))
        if row["http_method"] == "POST" and (js_required or mode in _POST_DISALLOWED_MODES):
            _record_error(
                result,
                idx,
                "http_method='POST' is only supported on plain HTTP monitors without JS rendering",
            )
            continue
        try:
            validate_json_wildcard_numeric_rules(mode, row["css_selector"], row["alert_config"])
        except ValueError as exc:
            _record_error(result, idx, str(exc))
            continue

        if mode == "readme":
            # Store the canonical GitHub URL so share links and alert emails
            # never show a bare "owner/repo" shorthand.
            try:
                from app.services.readme import normalize_readme_url

                url = normalize_readme_url(row["url"])
            except Exception as exc:  # noqa: BLE001
                _record_error(result, idx, str(exc))
                continue
            if url in existing_urls:
                result.skipped.append({"row": str(idx), "reason": "duplicate url", "url": url})
                continue
        else:
            url = row["url"]
            if url in url_validation_cache:
                err = url_validation_cache[url]
                if err is not None:
                    _record_error(result, idx, err)
                    continue
            else:
                try:
                    validate_url_for_fetch(url, resolve_dns=True)
                except SSRFError as exc:
                    _record_error(result, idx, str(exc))
                    continue

        if not quota_checked:
            try:
                assert_can_create_monitor(db, workspace)
            except Exception as exc:  # noqa: BLE001
                _record_error(result, idx, str(exc))
                break
            # Re-read count under the workspace FOR UPDATE lock acquired above
            # so concurrent bulk imports cannot overshoot max_monitors.
            if isinstance(db, Session):
                existing_count = (
                    db.scalar(
                        select(func.count())
                        .select_from(Monitor)
                        .where(Monitor.workspace_id == workspace.id)
                    )
                    or 0
                )
            quota_checked = True
        max_monitors = getattr(plan, "max_monitors", None)
        if max_monitors is not None and existing_count + len(result.created) >= max_monitors:
            _record_error(
                result,
                idx,
                f"Plan {plan.name} allows {max_monitors} monitors",
            )
            break

        mon = Monitor(
            id=uuid.uuid4(),
            workspace_id=workspace.id,
            name=row["name"][:255],
            url=url,
            mode=mode,
            css_selector=row["css_selector"],
            wait_selector=row.get("wait_selector"),
            schedule_interval_minutes=row["schedule_interval_minutes"],
            timezone=row["timezone"],
            next_run_at=datetime.now(UTC),
            enabled=True,
            config_version=1,
            timeout_seconds=settings.default_timeout_seconds,
            max_response_bytes=settings.default_max_response_bytes,
            js_required=js_required,
            screenshots_enabled=screenshots_enabled,
            http_method=row["http_method"],
            request_body=row.get("request_body") if row["http_method"] == "POST" else None,
            watch_note=row.get("watch_note"),
            semantic_trigger=row.get("semantic_trigger"),
            tags=row.get("tags"),
            ignore_selectors=row.get("ignore_selectors"),
            ignore_regexes=row.get("ignore_regexes"),
            alert_config=row.get("alert_config"),
            base_interval_minutes=row["schedule_interval_minutes"],
        )
        db.add(mon)
        pending_versions.append(
            MonitorConfigVersion(
                monitor_id=mon.id,
                version=1,
                url=mon.url,
                mode=mon.mode,
                css_selector=mon.css_selector,
            )
        )
        existing_urls.add(mon.url)
        result.created.append(str(mon.id))

    if result.created:
        db.flush()
        for ver in pending_versions:
            db.add(ver)
        db.flush()

    return result
