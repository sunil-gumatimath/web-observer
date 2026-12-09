"""Property-based tests derived from historical bug fixes in git history.

Each test encodes the mathematical/logical invariant behind a past ``fix:`` commit
so the entire input space—not just a single example—is continuously fuzzed.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from PIL import Image

from app.auth import ROLE_RANK, _api_key_role
from app.scheduler import _claim_slot, _next_run_for_slot, _resolve_timezone
from app.security.ssrf import (
    SSRFError,
    browser_host_resolver_arg,
    is_same_browser_host,
    validate_ip_address,
)
from app.services.conditional import (
    _MAX_DIFF_COMPARE_CHARS,
    _MAX_REGEX_TEXT_CHARS,
    _bounded_search,
    _changed_char_count,
    _trim_common,
)
from app.services.domain_guard import domain_from_url
from app.services.extract import normalize_markdown_text, normalize_text
from app.services.rss import extract_rss_items
from app.services.structured import (
    ExtractionError,
    parse_json_body,
    resolve_json_path,
    stable_json_dumps,
)
from app.services.visual import encode_bounded_screenshot, hamming_distance_hex

# ---------------------------------------------------------------------------
# 1. URL / SSRF / IPv6 / Domain Guard (commits 4cee71b, 179b810, 29062e2)
# ---------------------------------------------------------------------------


@given(
    a=st.integers(10, 10),
    b=st.integers(0, 255),
    c=st.integers(0, 255),
    d=st.integers(0, 255),
)
def test_prop_ipv4_mapped_ipv6_private_always_rejected(a: int, b: int, c: int, d: int) -> None:
    """Any IPv4-mapped IPv6 address wrapping RFC1918/loopback/link-local must fail closed."""
    for ip_str in (
        f"::ffff:{a}.{b}.{c}.{d}",
        f"::ffff:127.{b}.{c}.{d}",
        f"::ffff:169.254.{c}.{d}",
        f"::ffff:192.168.{c}.{d}",
        f"64:ff9b::{a}.{b}.{c}.{d}",
    ):
        try:
            validate_ip_address(ip_str)
            raise AssertionError(f"Expected SSRFError for {ip_str}")
        except SSRFError:
            pass


@given(
    host=st.from_regex(r"[a-z0-9]{1,12}(\.[a-z0-9]{1,8}){1,2}", fullmatch=True),
    port=st.one_of(st.none(), st.integers(min_value=1, max_value=65535)),
    upper=st.booleans(),
    trailing_dot=st.booleans(),
)
def test_prop_is_same_browser_host_normalization(
    host: str, port: int | None, upper: bool, trailing_dot: bool
) -> None:
    """is_same_browser_host is case-insensitive, trailing-dot-insensitive, and port-independent."""
    rendered_host = host.upper() if upper else host
    if trailing_dot:
        rendered_host += "."
    url = f"https://{rendered_host}:{port}/path?x=1" if port else f"https://{rendered_host}/path"
    assert is_same_browser_host(url, host) is True
    assert is_same_browser_host(url, f"{host.upper()}.") is True


@given(s=st.text(min_size=0, max_size=80))
def test_prop_domain_from_url_never_hardcodes_github(s: str) -> None:
    """Strings without a parsed authority must return 'unknown' and never 'github.com'."""
    from urllib.parse import urlparse

    try:
        parsed_host = urlparse(s).hostname
    except ValueError:
        return
    if parsed_host is None:
        assert domain_from_url(s) == "unknown"


def test_prop_browser_host_resolver_empty_ips_fails() -> None:
    from types import SimpleNamespace

    try:
        browser_host_resolver_arg(SimpleNamespace(hostname="example.com", resolved_ips=()))
        raise AssertionError("Expected SSRFError for empty resolved_ips")
    except SSRFError:
        pass


# ---------------------------------------------------------------------------
# 2. Timezone / DST / Scheduler (commits 1bb1543, 4abede4, 59ed72e, 66603fb)
# ---------------------------------------------------------------------------


@given(tz_name=st.one_of(st.none(), st.text(min_size=0, max_size=64)))
def test_prop_resolve_timezone_never_raises(tz_name: str | None) -> None:
    """_resolve_timezone must never crash on arbitrary/malformed timezone strings."""
    tz = _resolve_timezone(tz_name)
    assert tz is not None


@given(
    interval=st.sampled_from([1, 5, 15, 30, 60, 120, 360, 1440, 2880]),
    offset_sec=st.integers(min_value=0, max_value=86400 * 365),
    tz_name=st.sampled_from(["UTC", "America/New_York", "Europe/Berlin", "Asia/Tokyo"]),
)
def test_prop_claim_slot_and_next_run_invariants(
    interval: int, offset_sec: int, tz_name: str
) -> None:
    """_claim_slot(now) <= now, is idempotent on its own slot, and _next_run_for_slot > now."""
    now = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset_sec)
    slot = _claim_slot(now, interval, timezone=tz_name)
    nxt = _next_run_for_slot(now, interval, timezone=tz_name)
    assert slot <= now
    assert nxt > now
    assert _claim_slot(slot, interval, timezone=tz_name) == slot


@given(interval=st.sampled_from([5, 10, 15, 30, 60]))
def test_prop_dst_fallback_distinct_slots(interval: int) -> None:
    """During DST fall-back repeated hour, fold=0 and fold=1 must yield distinct UTC slots."""
    tz = ZoneInfo("America/New_York")
    t_fold0 = datetime(2026, 11, 1, 1, 15, tzinfo=tz, fold=0).astimezone(UTC)
    t_fold1 = datetime(2026, 11, 1, 1, 15, tzinfo=tz, fold=1).astimezone(UTC)
    assert _claim_slot(t_fold0, interval, timezone="America/New_York") != _claim_slot(
        t_fold1, interval, timezone="America/New_York"
    )


# ---------------------------------------------------------------------------
# 3. Conditional Rules / _trim_common / _bounded_search (674fde6, 35e260a, b3794fd)
# ---------------------------------------------------------------------------


@given(a=st.text(max_size=300), b=st.text(max_size=300))
def test_prop_trim_common_reconstruction(a: str, b: str) -> None:
    """_trim_common strips only identical prefix/suffix without losing middle differences."""
    a_mid, b_mid = _trim_common(a, b)
    if a == b:
        assert a_mid == "" and b_mid == ""
    else:
        assert not (a_mid == "" and b_mid == "")
        if a_mid and b_mid:
            assert a_mid[0] != b_mid[0] or a_mid[-1] != b_mid[-1]
    assert _changed_char_count(a, a) == 0


@given(
    prefix_len=st.integers(
        min_value=_MAX_DIFF_COMPARE_CHARS + 100, max_value=_MAX_DIFF_COMPARE_CHARS + 5000
    ),
    edit=st.text(min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("L", "N"))),
)
def test_prop_changed_char_count_detects_long_page_tail_edits(prefix_len: int, edit: str) -> None:
    """Edits strictly beyond _MAX_DIFF_COMPARE_CHARS in the page tail must be detected (> 0)."""
    base = "a" * prefix_len
    assert _changed_char_count(base, base + edit) > 0


@given(
    tail_marker=st.from_regex(r"[A-Z]{6}[0-9]{4}", fullmatch=True),
)
def test_prop_bounded_search_finds_tail_and_ignores_middle(tail_marker: str) -> None:
    """_bounded_search finds matches in the tail window and ignores middle-only patterns."""
    pad = "x" * (_MAX_REGEX_TEXT_CHARS + 5000)
    text_tail = pad + pad + tail_marker
    assert _bounded_search(tail_marker, text_tail) is True

    text_mid = pad + tail_marker + pad
    assert _bounded_search(tail_marker, text_mid) is False


# ---------------------------------------------------------------------------
# 4. JSON / RSS / Text Normalization (c47b3b7, 2040643, 382b7ac)
# ---------------------------------------------------------------------------


@given(
    val=st.recursive(
        st.none()
        | st.booleans()
        | st.integers(min_value=-(10**9), max_value=10**9)
        | st.floats(allow_nan=False, allow_infinity=False, width=32)
        | st.text(max_size=20),
        lambda children: (
            st.lists(children, max_size=4)
            | st.dictionaries(st.text(min_size=1, max_size=10), children, max_size=4)
        ),
        max_leaves=10,
    )
)
def test_prop_json_roundtrip_strict_finite(val: object) -> None:
    """stable_json_dumps and parse_json_body round-trip finite JSON values."""
    dumped = stable_json_dumps(val)
    assert parse_json_body(dumped) == val


@given(bad=st.sampled_from(["NaN", "Infinity", "-Infinity", '{"x": NaN}', "[Infinity]"]))
def test_prop_parse_json_rejects_non_finite(bad: str) -> None:
    try:
        parse_json_body(bad)
        raise AssertionError(f"Expected ExtractionError for {bad}")
    except ExtractionError:
        pass


@given(
    xs=st.lists(st.integers(), min_size=1, max_size=20), idx=st.integers(min_value=0, max_value=19)
)
def test_prop_resolve_json_path_negative_indexing(xs: list[int], idx: int) -> None:
    idx = idx % len(xs)
    neg = idx - len(xs)
    assert resolve_json_path(xs, f"[{neg}]") == xs[idx]


@given(s=st.text(min_size=0, max_size=200).filter(lambda x: "&" not in x and "\ufeff" not in x))
def test_prop_normalize_text_and_markdown_idempotent(s: str) -> None:
    """Normalization is idempotent on plain text (single-pass entity/BOM decoding aside)."""
    n1 = normalize_text(s)
    assert normalize_text(n1) == n1
    m1 = normalize_markdown_text(s)
    assert normalize_markdown_text(m1) == m1


def test_normalize_single_pass_entity_and_bom() -> None:
    """Explicitly document single-pass HTML unescape and BOM strip behavior."""
    assert normalize_text("&amp;lt;") == "&lt;"
    assert normalize_markdown_text("\ufeff\ufeffhello") == "\ufeffhello"


@given(
    native_title=st.from_regex(r"[A-Za-z0-9 ]{3,20}", fullmatch=True),
    ext_title=st.from_regex(r"[A-Za-z0-9 ]{3,20}", fullmatch=True),
)
def test_prop_rss_native_title_beats_extension_namespace(native_title: str, ext_title: str) -> None:
    """Feed-native <title> always beats extension-namespace <itunes:title> regardless of order."""
    if native_title.strip() == ext_title.strip():
        return
    xml = (
        '<?xml version="1.0"?>'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
        "<channel><item>"
        f"<itunes:title>{ext_title}</itunes:title>"
        f"<title>{native_title}</title>"
        "<link>https://example.com/post</link>"
        "</item></channel></rss>"
    )
    items = extract_rss_items(xml)
    assert len(items) == 1
    assert native_title.strip() in items[0]


# ---------------------------------------------------------------------------
# 5. Auth / API Key Role (commits 89345d0, 37b5837)
# ---------------------------------------------------------------------------


@given(role=st.one_of(st.none(), st.text(max_size=24)))
def test_prop_api_key_role_never_owner_and_fails_closed(role: str | None) -> None:
    """_api_key_role never returns 'owner' and fails closed to 'viewer' for unknown roles."""
    from types import SimpleNamespace

    resolved = _api_key_role(SimpleNamespace(role=role))
    assert resolved != "owner"
    assert resolved in ROLE_RANK
    normalized = (role or "").strip().lower()
    allowed = set(ROLE_RANK) - {"owner"}
    if normalized not in allowed:
        assert resolved == "viewer"
    else:
        assert resolved == normalized


# ---------------------------------------------------------------------------
# 6. Visual Hashing & Bounded Screenshot (1bb1543, 59ed72e)
# ---------------------------------------------------------------------------


@given(
    a=st.integers(min_value=0, max_value=2**64 - 1),
    b=st.integers(min_value=0, max_value=2**64 - 1),
)
def test_prop_hamming_distance_metric_axioms(a: int, b: int) -> None:
    """hamming_distance_hex satisfies symmetry, identity of indiscernibles, and bounds."""
    ha, hb = f"{a:016x}", f"{b:016x}"
    assert hamming_distance_hex(ha, hb) == hamming_distance_hex(hb, ha)
    assert hamming_distance_hex(ha, ha) == 0
    assert (hamming_distance_hex(ha, hb) == 0) == (a == b)
    assert 0 <= hamming_distance_hex(ha, hb) <= 64


@hyp_settings(max_examples=15)
@given(
    w=st.integers(min_value=16, max_value=120),
    h=st.integers(min_value=16, max_value=120),
    max_bytes=st.integers(min_value=500, max_value=5000),
)
def test_prop_encode_bounded_screenshot_respects_byte_cap(w: int, h: int, max_bytes: int) -> None:
    """Whenever encode_bounded_screenshot returns a result, len(out) <= max_bytes."""
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (40, 120, 200)).save(buf, format="PNG")
    png = buf.getvalue()
    res = encode_bounded_screenshot(png, max_bytes=max_bytes)
    if res is not None:
        out, mime = res
        assert len(out) <= max_bytes
        assert mime in ("image/png", "image/webp", "image/jpeg")
        if len(png) <= max_bytes:
            assert out == png and mime == "image/png"
