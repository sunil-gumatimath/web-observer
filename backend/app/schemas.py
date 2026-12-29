from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import regex
from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from app.models.entities import MONITOR_MODES, PLAIN_HTTP_MODES, MonitorMode

# Why each plain-HTTP mode cannot be rendered in a browser. Describing the
# reason next to the mode keeps the 422 message useful; any mode added to
# PLAIN_HTTP_MODES is rejected automatically even without an entry here.
_PLAIN_HTTP_JS_REASONS: dict[str, str] = {
    MonitorMode.SITE_LINKS.value: "site_links monitors fetch the sitemap over plain HTTP",
    MonitorMode.RSS_FEED.value: "rss_feed monitors fetch RSS over plain HTTP",
    MonitorMode.README.value: "readme monitors fetch the README over plain HTTP",
    MonitorMode.SECURITY_SCAN.value: "security_scan scans run on Cloudflare's edge",
    MonitorMode.HTML_META.value: "html_meta monitors read raw HTML over plain HTTP",
}


def _reject_js_for_plain_http_modes(mode: str | None, js_required: bool | None) -> None:
    """Reject ``js_required`` for every mode that must be fetched over HTTP.

    The mode set lives in ``PLAIN_HTTP_MODES`` (entities.py) so this check can
    never drift from the workers that bounce a misrouted job back onto the
    HTTP queue.
    """
    if not js_required:
        return
    if mode not in PLAIN_HTTP_MODES:
        return
    reason = _PLAIN_HTTP_JS_REASONS.get(mode, f"{mode} monitors fetch over plain HTTP")
    raise ValueError(f"{reason}; js_required is not supported")


_EMAIL_ADAPTER: TypeAdapter[EmailStr] = TypeAdapter(EmailStr)


def validate_email_address(value: str) -> str:
    """Validate and normalize an email address using Pydantic's EmailStr."""
    return str(_EMAIL_ADAPTER.validate_python(value.strip()))


def _validate_timezone(value: str) -> str:
    tz_name = (value or "").strip()
    if not tz_name:
        raise ValueError("timezone must be a valid IANA timezone (e.g. UTC, Europe/Berlin)")
    if tz_name.upper() == "UTC":
        return "UTC"
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"unknown timezone: {tz_name}") from exc
    return tz_name


class HealthResponse(BaseModel):
    status: str
    version: str


MAX_TAG_LEN = 64
MAX_TAGS_COUNT = 10


def normalize_tags(v: list[str] | None) -> list[str] | None:
    """Lowercase, strip, cap length, dedupe, drop empties; None/empty -> None (untagged)."""
    if v is None:
        return None
    seen: list[str] = []
    for raw in v:
        t = str(raw or "").strip().lower()[:MAX_TAG_LEN]
        if t and t not in seen:
            seen.append(t)
    return seen[:MAX_TAGS_COUNT] or None


def _validate_monitor_url_scheme(v: str) -> str:
    """Allow http(s) URLs for all modes, plus GitHub shorthands for readme."""
    s = v.strip()
    if s.lower().startswith(("http://", "https://")):
        return v
    if re.match(r"^[\w.\-]+/[\w.\-]+$", s):
        return v
    if re.match(r"^(?:www\.)?github\.com/", s, re.IGNORECASE):
        return v
    raise ValueError("url must start with http:// or https:// (or owner/repo for readme)")


def _assert_readme_url(url: str) -> str:
    """Validate a readme monitor URL and return its canonical GitHub form.

    Raises ``ValueError`` (so Pydantic turns it into a 422) when the URL is
    not a GitHub repository. The canonical form (``https://github.com/owner/repo``)
    is what the router stores, so share links and alert emails never show a
    bare ``owner/repo`` shorthand.
    """
    from app.services.readme import normalize_readme_url

    try:
        return normalize_readme_url(url)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(str(exc)) from exc


_MAX_REQUEST_HEADERS = 10
_MAX_HEADER_NAME_LEN = 64
_MAX_HEADER_VALUE_LEN = 2048
_MAX_REQUEST_BODY_LEN = 65_536
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_FORBIDDEN_REQUEST_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "te",
        "trailer",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
    }
)
_POST_DISALLOWED_MODES = frozenset({"visual", "readme", "site_links", "security_scan"})


def validate_http_request_policy(
    *,
    mode: str | None,
    url: str | None,
    js_required: bool | None,
    http_method: str | None,
    request_body: str | None,
    request_headers: dict[str, str] | None,
) -> None:
    """Validate HTTP method, body, and custom header compatibility for a monitor."""
    from app.services.fetcher import has_credential_headers

    method = (http_method or "GET").strip().upper()
    if method == "POST":
        if js_required or mode in _POST_DISALLOWED_MODES:
            raise ValueError(
                "http_method='POST' is only supported on plain HTTP monitors without JS rendering"
            )
    elif request_body is not None and request_body != "":
        raise ValueError("request_body requires http_method='POST'")

    if request_headers:
        if js_required or mode in _POST_DISALLOWED_MODES:
            raise ValueError(
                "request_headers are only supported on plain HTTP monitors without JS rendering"
            )
        if (
            url
            and url.strip().lower().startswith("http://")
            and has_credential_headers(request_headers)
        ):
            raise ValueError(
                "Credential request headers (such as Authorization or Cookie) require an https:// URL"
            )


def _clean_http_method(v: object) -> str:
    if not isinstance(v, str):
        raise ValueError("http_method must be GET or POST")
    method = v.strip().upper()
    if method not in {"GET", "POST"}:
        raise ValueError("http_method must be GET or POST")
    return method


def sanitize_request_headers(raw: object) -> dict[str, str] | None:
    """Validate and clean custom HTTP headers; rejects CRLF, Host, and oversize values."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("request_headers must be an object mapping header names to values")
    if len(raw) > _MAX_REQUEST_HEADERS:
        raise ValueError(f"at most {_MAX_REQUEST_HEADERS} custom request headers allowed")
    cleaned: dict[str, str] = {}
    seen_lower: set[str] = set()
    for raw_k, raw_v in raw.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise ValueError("request_headers keys and values must be strings")
        k = raw_k.strip()
        v = raw_v.strip()
        if not k or len(k) > _MAX_HEADER_NAME_LEN or not _HEADER_NAME_RE.fullmatch(k):
            raise ValueError(f"invalid request header name: {k!r}")
        low = k.lower()
        if low in _FORBIDDEN_REQUEST_HEADERS:
            raise ValueError(f"request header {k!r} cannot be overridden")
        if low in seen_lower:
            raise ValueError(f"duplicate request header name: {k!r}")
        if len(v) > _MAX_HEADER_VALUE_LEN or any(c in v for c in ("\r", "\n", "\x00")):
            raise ValueError(f"invalid value for request header {k!r}")
        seen_lower.add(low)
        cleaned[k] = v
    return cleaned


def _clean_optional_selector(v: object) -> str | None:
    """Trim optional selector input; blank -> None, reject control chars & overlong values."""
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("selector must be a string")
    s = v.strip()
    if not s:
        return None
    if any(ch in s for ch in ("\r", "\n", "\x00")):
        raise ValueError("selector contains invalid control characters")
    if len(s) > MAX_SELECTOR_LEN:
        raise ValueError(f"selector longer than {MAX_SELECTOR_LEN} characters")
    return s


# ---- User-supplied caps (DoS boundaries) ------------------------------------
_MAX_IGNORE_REGEX_PATTERNS = 20
_MAX_REGEX_PATTERN_LEN = 256
_MAX_IGNORE_SELECTORS = 20
# Public: shared with bulk import. Enforced at the schema layer so rejected
# payloads never reach the pipeline; matching runtime guards exist in
# conditional.py / extract.py.
MAX_SELECTOR_LEN = 300
MAX_URL_LEN = 2048
_REGEX_ALERT_KEYS = ("regex_must_match", "regex_must_not_match")
_KEYWORD_ALERT_KEYS = ("keyword_must_include", "keyword_must_exclude")
_BOOL_ALERT_KEYS = ("track_stock",)
# Numeric alert_config thresholds are validated at the API boundary: stored
# rows created before this cap are still handled defensively in conditional.py.
# bool is rejected explicitly (isinstance(True, int) is True in Python).
_NUMERIC_ALERT_KEYS = (
    "price_below",
    "price_above",
    "value_below",
    "value_above",
    "percent_change",
    "cooldown_minutes",
    "flap_window_minutes",
)
_INT_ALERT_KEYS = (
    "min_diff_chars",
    "list_min_added",
    "list_min_removed",
    "flap_max_alerts",
)
_NUMERIC_ALERT_MAX: dict[str, float] = {
    "price_below": 1e15,
    "price_above": 1e15,
    "value_below": 1e15,
    "value_above": 1e15,
    "percent_change": 10_000,
    "cooldown_minutes": 525_600,
    "flap_window_minutes": 525_600,
}
_INT_ALERT_MIN = {
    "min_diff_chars": 0,
    "list_min_added": 0,
    "list_min_removed": 0,
    "flap_max_alerts": 1,
}
_INT_ALERT_MAX = {
    "min_diff_chars": 1_000_000,
    "list_min_added": 1_000_000,
    "list_min_removed": 1_000_000,
    "flap_max_alerts": 10_000,
}
_ALLOWED_ALERT_KEYS = frozenset(
    _REGEX_ALERT_KEYS
    + _KEYWORD_ALERT_KEYS
    + _BOOL_ALERT_KEYS
    + _NUMERIC_ALERT_KEYS
    + _INT_ALERT_KEYS
)
_MAX_ALERT_CONFIG_BYTES = 4096


def _is_unbounded_quantifier(pat: str, idx: int) -> bool:
    """Return True if pat[idx:] starts with +, *, or an open-ended {m,} quantifier."""
    if idx >= len(pat):
        return False
    ch = pat[idx]
    if ch in ("+", "*"):
        return True
    if ch == "{":
        close = pat.find("}", idx + 1)
        if close != -1:
            body = pat[idx + 1 : close]
            if "," in body:
                _, hi = body.split(",", 1)
                return hi.strip() == ""
    return False


def _has_nested_unbounded_quantifier(pat: str) -> bool:
    """Detect unbounded quantifiers nested inside another unbounded group quantifier."""
    group_has_unbounded: list[bool] = []
    in_char_class = False
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "\\":
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            group_has_unbounded.append(False)
            i += 1
            continue
        if ch == ")" and group_has_unbounded:
            inner_unbounded = group_has_unbounded.pop()
            is_outer_unbounded = _is_unbounded_quantifier(pat, i + 1)
            if inner_unbounded and is_outer_unbounded:
                return True
            if (inner_unbounded or is_outer_unbounded) and group_has_unbounded:
                group_has_unbounded[-1] = True
            i += 1
            continue
        if _is_unbounded_quantifier(pat, i) and group_has_unbounded:
            group_has_unbounded[-1] = True
        i += 1
    return False


def _validate_regex_patterns(patterns: list[str] | None) -> list[str] | None:
    """Validate user-supplied regex patterns: count, length, compilability, and ReDoS safety."""
    if patterns is None:
        return None
    if len(patterns) > _MAX_IGNORE_REGEX_PATTERNS:
        raise ValueError(f"at most {_MAX_IGNORE_REGEX_PATTERNS} regex patterns allowed")
    cleaned: list[str] = []
    for raw in patterns:
        pat = str(raw or "")
        if not pat:
            continue
        if len(pat) > _MAX_REGEX_PATTERN_LEN:
            raise ValueError(f"regex pattern longer than {_MAX_REGEX_PATTERN_LEN} characters")
        try:
            rx = regex.compile(pat)
        except (regex.error, re.error) as exc:
            raise ValueError(f"invalid regex {pat!r}: {exc}") from exc
        if _has_nested_unbounded_quantifier(pat):
            raise ValueError(f"unsafe regex {pat!r}: nested unbounded quantifiers are not allowed")
        # Quick probe with engine timeout catches non-nested exponential patterns (e.g. (a|aa)+b).
        lits = "".join(dict.fromkeys(c for c in pat if c.isalnum() or c in " _-./:"))[:4] or "a"
        for probe in ("a" * 32 + "!", (lits[0] * 32) + "!"):
            try:
                rx.search(probe, timeout=0.02)
            except TimeoutError as exc:
                raise ValueError(
                    f"unsafe regex {pat!r}: pattern triggers excessive backtracking"
                ) from exc
        cleaned.append(pat)
    return cleaned or None


def _validate_selector_list(selectors: list[str] | None) -> list[str] | None:
    if selectors is None:
        return None
    if len(selectors) > _MAX_IGNORE_SELECTORS:
        raise ValueError(f"at most {_MAX_IGNORE_SELECTORS} selectors allowed")
    from selectolax.parser import HTMLParser

    probe = HTMLParser("<p></p>")
    cleaned: list[str] = []
    for raw in selectors:
        sel = str(raw or "").strip()
        if not sel:
            continue
        if len(sel) > MAX_SELECTOR_LEN:
            raise ValueError(f"selector longer than {MAX_SELECTOR_LEN} characters")
        try:
            probe.css(sel)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"invalid CSS selector {sel!r}: {exc}") from exc
        cleaned.append(sel)
    return cleaned or None


_JSON_WILDCARD_NUMERIC_KEYS = ("value_below", "value_above", "percent_change")


def validate_json_wildcard_numeric_rules(
    mode: str | None, css_selector: str | None, alert_config: dict | None
) -> None:
    """Reject numeric thresholds on [*] wildcard JSONPaths that evaluate to arrays."""
    if mode != "json_field" or "[*]" not in (css_selector or ""):
        return
    if not isinstance(alert_config, dict):
        return
    if any(k in alert_config for k in _JSON_WILDCARD_NUMERIC_KEYS):
        raise ValueError(
            "Numeric threshold rules (value_below, value_above, percent_change) "
            "require a scalar JSONPath without [*] wildcards"
        )


def _validate_alert_config(cfg: dict | None) -> dict | None:
    """Validate regex and numeric alert rules inside an alert_config dict."""
    if cfg is None:
        return None
    if not isinstance(cfg, dict):
        raise ValueError("alert_config must be an object")
    unknown = sorted(set(cfg.keys()) - _ALLOWED_ALERT_KEYS)
    if unknown:
        raise ValueError(f"Unsupported alert_config keys: {', '.join(unknown)}")
    try:
        serialized = json.dumps(cfg)
    except (TypeError, ValueError) as exc:
        raise ValueError("alert_config must be JSON-serializable") from exc
    if len(serialized.encode("utf-8")) > _MAX_ALERT_CONFIG_BYTES:
        raise ValueError(f"alert_config exceeds maximum size of {_MAX_ALERT_CONFIG_BYTES} bytes")
    for key in _REGEX_ALERT_KEYS:
        if key in cfg:
            pat = cfg[key]
            if not isinstance(pat, str) or not pat.strip():
                raise ValueError(f"alert_config.{key} must be a non-empty regex string")
            if len(pat) > _MAX_REGEX_PATTERN_LEN:
                raise ValueError(
                    f"alert_config.{key} longer than {_MAX_REGEX_PATTERN_LEN} characters"
                )
            _validate_regex_patterns([pat])
    cfg = dict(cfg)
    for key in _NUMERIC_ALERT_KEYS + _INT_ALERT_KEYS:
        if key not in cfg:
            continue
        value = cfg[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"alert_config.{key} must be a number")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"alert_config.{key} must be finite")
        if key in _INT_ALERT_KEYS:
            if int(value) != value:
                raise ValueError(f"alert_config.{key} must be an integer")
            coerced = int(value)
            if coerced < _INT_ALERT_MIN[key]:
                raise ValueError(f"alert_config.{key} must be >= {_INT_ALERT_MIN[key]}")
            if coerced > _INT_ALERT_MAX[key]:
                raise ValueError(f"alert_config.{key} must be <= {_INT_ALERT_MAX[key]}")
            cfg[key] = coerced
        elif value < 0:
            raise ValueError(f"alert_config.{key} must be >= 0")
        elif value > _NUMERIC_ALERT_MAX[key]:
            raise ValueError(f"alert_config.{key} must be <= {_NUMERIC_ALERT_MAX[key]}")
    for key in _KEYWORD_ALERT_KEYS:
        if key in cfg:
            raw_kw = cfg[key]
            if not isinstance(raw_kw, str) or not any(part.strip() for part in raw_kw.split(",")):
                raise ValueError(f"alert_config.{key} must be a non-empty keyword string")
            if len(raw_kw) > _MAX_REGEX_PATTERN_LEN:
                raise ValueError(
                    f"alert_config.{key} longer than {_MAX_REGEX_PATTERN_LEN} characters"
                )
    for key in _BOOL_ALERT_KEYS:
        if key in cfg and not isinstance(cfg[key], bool):
            raise ValueError(f"alert_config.{key} must be a boolean")
    return cfg


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class WorkspaceOut(BaseModel):
    id: uuid.UUID
    name: str
    digest_cadence: str = "none"
    digest_hour_utc: int = 14
    ai_summaries_enabled: bool = True
    plan: str = "free"
    plan_status: str = "active"
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WorkspaceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    digest_cadence: str | None = None
    digest_hour_utc: int | None = Field(default=None, ge=0, le=23)
    ai_summaries_enabled: bool | None = None
    # Per-account (bring-your-own) integration keys. Sent to override the
    # server-managed defaults; the stored keys are never returned in API output.
    llm_api_key: str | None = Field(default=None, max_length=8192)
    llm_api_base: str | None = Field(default=None, max_length=2048)
    llm_model: str | None = Field(default=None, max_length=128)
    resend_api_key: str | None = Field(default=None, max_length=8192)
    email_from: str | None = Field(default=None, max_length=320)

    @field_validator("email_from")
    @classmethod
    def validate_email_from(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return ""
        if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
            raise ValueError("email_from must not contain control characters")
        if "<" in cleaned or ">" in cleaned:
            match = re.fullmatch(r"[^<>]*<([^<>]+)>", cleaned)
            if not match:
                raise ValueError("email_from must be a valid email address")
            addr = match.group(1).strip()
        else:
            addr = cleaned
        try:
            validate_email_address(addr)
        except ValidationError as exc:
            raise ValueError("email_from must be a valid email address") from exc
        return cleaned

    @field_validator("digest_cadence")
    @classmethod
    def validate_cadence(cls, v: str | None) -> str | None:
        if v is not None and v not in ("none", "daily", "weekly"):
            raise ValueError("digest_cadence must be none, daily, or weekly")
        return v

    @field_validator("llm_api_base")
    @classmethod
    def validate_llm_base(cls, v: str | None) -> str | None:
        if v is not None and v.strip():
            from app.services.ai_summary import validate_provider_base

            return validate_provider_base(v, resolve_dns=False)
        if v == "":  # allow clearing
            return ""
        return v


class LatestChangeOut(BaseModel):
    id: uuid.UUID
    change_category: str | None = None
    ai_summary: str | None = None
    diff_summary: str | None = None
    title: str | None = None
    impact: str | None = None
    confidence: float | None = None
    is_read: bool = False
    is_noise: bool = False
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class _MonitorRuleMixin:
    """Shared ignore-pattern, selector-list, and mode validators."""

    @field_validator("ignore_regexes")
    @classmethod
    def _check_ignore_regexes(cls, v: list[str] | None) -> list[str] | None:
        return _validate_regex_patterns(v)

    @field_validator("ignore_selectors")
    @classmethod
    def _check_ignore_selectors(cls, v: list[str] | None) -> list[str] | None:
        return _validate_selector_list(v)

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str | None) -> str | None:
        if v is not None and v not in MONITOR_MODES:
            raise ValueError(f"mode must be one of {', '.join(MONITOR_MODES)}")
        return v


class _MonitorValidationMixin(_MonitorRuleMixin):
    """Shared field validators and plain-HTTP guards for create/update schemas."""

    @field_validator("wait_selector", mode="before")
    @classmethod
    def _clean_wait_selector(cls, v: object) -> str | None:
        return _clean_optional_selector(v)

    @field_validator("request_headers")
    @classmethod
    def _check_request_headers(cls, v: object) -> dict[str, str] | None:
        return sanitize_request_headers(v)

    @field_validator("alert_config")
    @classmethod
    def _check_alert_config(cls, v: dict | None) -> dict | None:
        return _validate_alert_config(v)

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if len(v) > MAX_TAGS_COUNT:
            raise ValueError(f"at most {MAX_TAGS_COUNT} tags allowed")
        for raw in v:
            if len(str(raw or "").strip()) > MAX_TAG_LEN:
                raise ValueError(f"each tag must be at most {MAX_TAG_LEN} characters")
        return normalize_tags(v)

    @field_validator("url")
    @classmethod
    def validate_url_scheme(cls, v: str | None) -> str | None:
        return None if v is None else _validate_monitor_url_scheme(v)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str | None) -> str | None:
        return None if v is None else _validate_timezone(v)

    @model_validator(mode="after")
    def check_plain_http_js(self) -> _MonitorValidationMixin:
        # site_links / readme / rss_feed / security_scan / html_meta fetch over
        # plain HTTP; the browser queue would snapshot the wrong content.
        _reject_js_for_plain_http_modes(
            getattr(self, "mode", None), getattr(self, "js_required", None)
        )
        return self


class MonitorCreate(_MonitorValidationMixin, BaseModel):
    name: str = Field(min_length=1, max_length=255)
    url: str = Field(max_length=MAX_URL_LEN)
    mode: str = "page_content"
    css_selector: str | None = Field(default=None, max_length=MAX_SELECTOR_LEN)
    wait_selector: str | None = Field(default=None, max_length=MAX_SELECTOR_LEN)
    schedule_interval_minutes: int | None = Field(default=None, ge=1, le=525_600)
    timezone: str = Field(default="UTC", max_length=64)
    timeout_seconds: int = Field(default=30, ge=5, le=120)
    max_response_bytes: int = Field(default=2_000_000, ge=1024, le=10_000_000)
    notification_email: EmailStr | None = None
    js_required: bool = False
    watch_note: str | None = Field(default=None, max_length=2000)
    semantic_trigger: str | None = Field(default=None, max_length=2000)
    ignore_selectors: list[str] | None = None
    ignore_regexes: list[str] | None = None
    screenshots_enabled: bool = False
    http_method: str = "GET"
    request_headers: dict[str, str] | None = None
    request_body: str | None = Field(default=None, max_length=_MAX_REQUEST_BODY_LEN)
    alert_config: dict | None = None
    tags: list[str] | None = Field(default=None, max_length=10)
    # If true, enqueue an initial check in the same request (avoids a second
    # round-trip from the frontend). The worker still re-validates the URL.
    run_now: bool = False

    @field_validator("http_method", mode="before")
    @classmethod
    def _check_http_method(cls, v: object) -> str:
        return _clean_http_method("GET" if v is None else v)

    @model_validator(mode="after")
    def check_required_selectors(self) -> MonitorCreate:
        if self.mode == "list_items" and not (self.css_selector or "").strip():
            raise ValueError("css_selector is required for list_items monitors")
        if self.mode == "json_field" and not (self.css_selector or "").strip():
            raise ValueError(
                "css_selector is required for json_field monitors (a JSON path like $.data.price)"
            )
        return self

    @model_validator(mode="after")
    def check_readme_url(self) -> MonitorCreate:
        if self.mode == "readme":
            # Must be a GitHub repository — the fetch path only ever talks to
            # api.github.com / raw.githubusercontent.com, so any other host is
            # guaranteed to fail after burning probes.
            _assert_readme_url(self.url)
        else:
            s = self.url.strip()
            if not s.lower().startswith(("http://", "https://")):
                raise ValueError("url must start with http:// or https://")
        return self

    @model_validator(mode="after")
    def apply_mode_interval_default(self) -> MonitorCreate:
        if self.mode == "visual":
            self.js_required = True
            self.screenshots_enabled = True
        validate_http_request_policy(
            mode=self.mode,
            url=self.url,
            js_required=self.js_required,
            http_method=self.http_method,
            request_body=self.request_body,
            request_headers=self.request_headers,
        )
        validate_json_wildcard_numeric_rules(self.mode, self.css_selector, self.alert_config)
        if self.schedule_interval_minutes is None:
            # Product price checks default to daily; everything else is hourly.
            self.schedule_interval_minutes = 1440 if self.mode == "product_price" else 60
        return self


class MonitorUpdate(_MonitorValidationMixin, BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, max_length=MAX_URL_LEN)
    mode: str | None = None
    css_selector: str | None = Field(default=None, max_length=MAX_SELECTOR_LEN)
    wait_selector: str | None = Field(default=None, max_length=MAX_SELECTOR_LEN)
    schedule_interval_minutes: int | None = Field(default=None, ge=1, le=525_600)
    timezone: str | None = Field(default=None, max_length=64)
    timeout_seconds: int | None = Field(default=None, ge=5, le=120)
    max_response_bytes: int | None = Field(default=None, ge=1024, le=10_000_000)
    enabled: bool | None = None
    js_required: bool | None = None
    watch_note: str | None = Field(default=None, max_length=2000)
    semantic_trigger: str | None = Field(default=None, max_length=2000)
    ignore_selectors: list[str] | None = None
    ignore_regexes: list[str] | None = None
    screenshots_enabled: bool | None = None
    http_method: str | None = None
    request_headers: dict[str, str] | None = None
    request_body: str | None = Field(default=None, max_length=_MAX_REQUEST_BODY_LEN)
    alert_config: dict | None = None
    tags: list[str] | None = Field(default=None, max_length=10)

    @field_validator("http_method", mode="before")
    @classmethod
    def _check_update_http_method(cls, v: object) -> str | None:
        return None if v is None else _clean_http_method(v)

    @model_validator(mode="after")
    def check_required_selectors(self) -> MonitorUpdate:
        # Only reject when this PATCH explicitly blanks the selector; router
        # validates merged state when switching mode without resending selector.
        if "css_selector" in self.model_fields_set and (
            self.css_selector is None or not self.css_selector.strip()
        ):
            if self.mode == "list_items":
                raise ValueError("css_selector is required for list_items monitors")
            if self.mode == "json_field":
                raise ValueError(
                    "css_selector is required for json_field monitors "
                    "(a JSON path like $.data.price)"
                )
        return self

    @model_validator(mode="after")
    def apply_visual_defaults(self) -> MonitorUpdate:
        if self.mode == "visual":
            self.js_required = True
            self.screenshots_enabled = True
        if (
            self.http_method == "GET"
            and "request_body" in self.model_fields_set
            and self.request_body is not None
            and self.request_body != ""
        ):
            raise ValueError("request_body requires http_method='POST'")
        return self

    @model_validator(mode="after")
    def check_readme_url(self) -> MonitorUpdate:
        if self.url is None:
            return self
        if self.mode == "readme":
            _assert_readme_url(self.url)
            return self
        s = self.url.strip()
        if s.lower().startswith(("http://", "https://")):
            return self
        if self.mode is not None:
            raise ValueError("url must start with http:// or https://")
        # mode is omitted (None): allow GitHub shorthand so PATCH {"url": "owner/repo"}
        # works on existing readme monitors; router rejects non-http(s) otherwise.
        _assert_readme_url(self.url)
        return self


class MonitorOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    url: str
    mode: str
    css_selector: str | None
    wait_selector: str | None = None
    schedule_interval_minutes: int
    timezone: str
    next_run_at: datetime
    enabled: bool
    config_version: int
    timeout_seconds: int = 30
    js_required: bool = False
    watch_note: str | None = None
    semantic_trigger: str | None = None
    ignore_selectors: list[str] | None = None
    ignore_regexes: list[str] | None = None
    alert_config: dict | None = None
    consecutive_failures: int = 0
    tags: list[str] | None = None
    screenshots_enabled: bool = False
    http_method: str = "GET"
    request_body: str | None = None
    configured_header_names: list[str] | None = None
    brand: dict | None = None
    created_at: datetime
    latest_change: LatestChangeOut | None = None

    @field_validator("http_method", mode="before")
    @classmethod
    def _default_out_http_method(cls, v: object) -> str:
        return str(v).strip().upper() if isinstance(v, str) and v.strip() else "GET"

    model_config = ConfigDict(from_attributes=True)


class MonitorRunOut(BaseModel):
    id: uuid.UUID
    monitor_id: uuid.UUID
    workspace_id: uuid.UUID
    config_version: int
    status: str
    attempt: int
    scheduled_at: datetime
    queued_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    http_status: int | None
    latency_ms: int | None
    content_hash: str | None
    snapshot_id: uuid.UUID | None
    error_code: str | None
    error_message: str | None
    screenshot_url: str | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MonitorRunLogOut(MonitorRunOut):
    """Run with monitor context for the workspace-wide Logs view."""

    monitor_name: str
    monitor_url: str
    # Set when the run produced a change event (links to the diff view).
    change_id: uuid.UUID | None = None
    changed: bool = False


MonitorRunDetailOut = MonitorRunLogOut


class RunLogPage(BaseModel):
    """Paginated run-log list (newest first)."""

    items: list[MonitorRunLogOut]
    total: int
    limit: int
    offset: int


class ChangeEventOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    monitor_id: uuid.UUID
    # Detached when the run is retired by retention (see migration 015).
    run_id: uuid.UUID | None
    previous_snapshot_id: uuid.UUID | None
    new_snapshot_id: uuid.UUID
    previous_hash: str | None
    new_hash: str
    diff_summary: str | None
    ai_summary: str | None = None
    change_category: str | None = None
    title: str | None = None
    impact: str | None = None
    confidence: float | None = None
    is_noise: bool = False
    is_read: bool = False
    screenshot_url: str | None = None
    created_at: datetime

    @field_validator("is_noise", "is_read", mode="before")
    @classmethod
    def _coerce_bool_flags(cls, v: object) -> bool:
        return bool(v) if v is not None else False

    model_config = ConfigDict(from_attributes=True)


class ChangeEventDetail(ChangeEventOut):
    diff: str | None = None
    previous_text: str | None = None
    new_text: str | None = None
    mode: str | None = None
    previous_run_id: uuid.UUID | None = None
    previous_screenshot_url: str | None = None
    diff_screenshot_url: str | None = None


class AlertInboxItem(ChangeEventOut):
    """Change event with monitor context for the workspace alerts inbox."""

    monitor_name: str
    monitor_url: str
    monitor_brand: dict | None = None


class AlertsSummary(BaseModel):
    total: int
    unread: int
    noise: int


class ChangeActivityDay(BaseModel):
    date: str  # YYYY-MM-DD (UTC)
    count: int
    by_category: dict[str, int] = {}  # category -> count; null maps to "uncategorized"


class ChangeActivityOut(BaseModel):
    days: int
    total: int
    start_date: str  # YYYY-MM-DD (UTC)
    end_date: str  # YYYY-MM-DD (UTC)
    counts: list[int]  # oldest-first, len == days
    buckets: list[ChangeActivityDay]  # oldest-first, len == days
    categories: list[str] = []  # categories present, by total desc ("uncategorized" last)


class NoiseFeedbackIn(BaseModel):
    is_noise: bool


class ValuePoint(BaseModel):
    t: datetime
    value: float


class ValueHistoryOut(BaseModel):
    monitor_id: uuid.UUID
    mode: str
    points: list[ValuePoint] = []


class ReadStateIn(BaseModel):
    is_read: bool = True


class SnapshotAccessOut(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID | None = None
    content_hash: str
    content_type: str | None
    byte_size: int | None
    normalized_text: str
    raw_download_url: str | None
    created_at: datetime


class ManualRunOut(BaseModel):
    run_id: uuid.UUID
    status: str
    message: str


class SeedResponse(BaseModel):
    user_id: uuid.UUID
    workspace_id: uuid.UUID
    email: str


class MeOut(BaseModel):
    id: uuid.UUID | None
    email: str | None
    github_user_id: str | None = None
    github_login: str | None = None
    avatar_url: str | None = None
    is_internal: bool
    workspaces: list[WorkspaceOut]


class NotificationChannelCreate(BaseModel):
    type: str = "email"
    address: str = Field(min_length=3, max_length=320)
    enabled: bool = True

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        if v not in ("email", "slack", "discord"):
            raise ValueError("type must be email, slack, or discord")
        return v

    @field_validator("address")
    @classmethod
    def validate_address(cls, v: str, info) -> str:
        t = info.data.get("type") or "email"
        v = v.strip()
        if t == "email":
            try:
                return validate_email_address(v)
            except ValidationError as exc:
                raise ValueError("valid email address required") from exc
        elif t in ("slack", "discord"):
            if not v.lower().startswith("https://"):
                raise ValueError(f"{t} channel requires an https webhook URL")
        return v


class NotificationChannelUpdate(BaseModel):
    address: str | None = Field(default=None, min_length=3, max_length=320)
    enabled: bool | None = None


class NotificationChannelOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    type: str
    address: str
    enabled: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# webdog.ai parity: public share links + team invite links
# ---------------------------------------------------------------------------


class ShareLinkCreate(BaseModel):
    expires_days: int | None = Field(default=30, gt=0, le=90)
    note: str | None = Field(default=None, max_length=500)


class ShareLinkOut(BaseModel):
    id: uuid.UUID
    monitor_id: uuid.UUID
    token: str
    url: str
    enabled: bool
    expires_at: datetime | None
    created_at: datetime
    note: str | None = None


class PublicShareMonitorOut(BaseModel):
    monitor_id: uuid.UUID
    name: str
    url: str
    mode: str
    watch_note: str | None = None
    brand: dict | None = None


class PublicShareAlertOut(BaseModel):
    id: uuid.UUID
    change_category: str | None = None
    title: str | None = None
    impact: str | None = None
    confidence: float | None = None
    is_noise: bool = False
    ai_summary: str | None = None
    diff_summary: str | None = None
    diff: str | None = None
    new_hash: str
    previous_hash: str | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PublicShareOut(BaseModel):
    monitor: PublicShareMonitorOut
    alerts: list[PublicShareAlertOut]
    total: int


class WorkspaceInviteCreate(BaseModel):
    role: str = Field(default="member", max_length=32)
    max_uses: int = Field(default=5, ge=1, le=100)
    expires_days: int | None = Field(default=7, gt=0, le=365)


class WorkspaceInviteOut(BaseModel):
    id: uuid.UUID
    token: str
    url: str
    role: str
    max_uses: int
    use_count: int
    expires_at: datetime | None
    created_at: datetime


class WorkspaceInviteRedeemOut(BaseModel):
    workspace_id: uuid.UUID
    workspace_name: str
    role: str
    message: str


class BrandInfoRequest(BaseModel):
    url: str = Field(max_length=MAX_URL_LEN)


class BrandInfoOut(BaseModel):
    title: str | None = None
    description: str | None = None
    logo_url: str | None = None
    hero_url: str | None = None
    logo_candidates: list[str] = []
    hero_candidates: list[str] = []
    # Whether brand asset re-hosting is available for this monitor (always true;
    # the field is a forward-compat hint for the UI).
    assets_available: bool = True
