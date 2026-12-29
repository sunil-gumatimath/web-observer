"""Conditional alert evaluation for monitors."""

from __future__ import annotations

import difflib
import logging
import math
import time
from typing import Any

import regex

from app.models.entities import LIST_DIFF_MODES
from app.services.structured import diff_lists, items_from_normalized

logger = logging.getLogger(__name__)

# User-supplied regexes run inside check workers against fetched page text.
# Two mitigations keep a pathological pattern from stalling a shared worker:
# the pattern itself is validated/capped at the schema layer, and the text it
# is applied to is hard-capped here. An oversized/invalid/timed-out pattern
# yields None: must_match suppresses, and must_not_match suppresses with an
# explicit reason — neither rule fails open silently.
_MAX_PATTERN_LEN = 256
_MAX_REGEX_TEXT_CHARS = 200_000

# Cap on the strings compared by difflib when sizing a change. Snapshot text
# can reach ~50k chars; character-level SequenceMatcher is worst-case quadratic,
# so inputs whose differing middle exceeds _EXACT_DIFF_CHARS fall back to
# line/chunk tokens with bounded character refinement on unequal spans.
_MAX_DIFF_COMPARE_CHARS = 50_000
_EXACT_DIFF_CHARS = 4_000
_DIFF_CHUNK_CHARS = 64
_MAX_REFINE_CHARS = 16_000


# Seconds. A catastrophic-backtracking pattern is cut off instead of
# pinning a shared check worker.
_BOUNDED_SEARCH_TIMEOUT = 0.05


def _search_spans(text: str) -> tuple[tuple[int, int], ...]:
    """The ``(pos, endpos)`` windows a rule is matched against.

    Long pages are searched at both ends. Nav and boilerplate sit at the top,
    while the footer, price block and form a rule is usually authored against
    sit at the bottom — a head-only window made those rules unmatchable once
    the page passed ``_MAX_REGEX_TEXT_CHARS``.

    The windows are offsets into the whole text, not slices: the engine keeps
    seeing the real string, so ``^``, ``\\A`` and a lookbehind mean what they
    mean on the full page instead of matching (or failing) at an artificial
    window edge.
    """
    text = text or ""
    length = len(text)
    if length <= _MAX_REGEX_TEXT_CHARS:
        return ((0, length),)
    return ((0, _MAX_REGEX_TEXT_CHARS), (length - _MAX_REGEX_TEXT_CHARS, length))


def _window_search(
    pattern: str, text: str, pos: int, endpos: int, *, timeout: float = _BOUNDED_SEARCH_TIMEOUT
) -> Any:
    """regex.search over one window; raises regex.error / TimeoutError."""
    # pi-lens-ignore: python-unsafe-regex - length-capped, time-bounded,
    # auth-scoped; regex.search forwards timeout into the engine.
    return regex.search(
        pattern,
        text,
        flags=regex.IGNORECASE,
        pos=pos,
        endpos=endpos,
        timeout=timeout,
    )


def _window_match(
    pattern: str, text: str, pos: int, endpos: int, *, timeout: float = _BOUNDED_SEARCH_TIMEOUT
) -> Any:
    """regex.match anchored at *pos*; raises regex.error / TimeoutError."""
    # pi-lens-ignore: python-unsafe-regex - length-capped, time-bounded,
    # auth-scoped; regex.match forwards timeout into the engine.
    return regex.match(
        pattern,
        text,
        flags=regex.IGNORECASE,
        pos=pos,
        endpos=endpos,
        timeout=timeout,
    )


def _bounded_search(pattern: str, text: str) -> bool | None:
    """regex.search with caps; None if invalid, oversized or timed out.

    Each window is bounded by ``_MAX_REGEX_TEXT_CHARS`` and a shared
    ``_BOUNDED_SEARCH_TIMEOUT`` budget per window. ``endpos`` makes ``$`` report
    the end of the *window* (including right before a trailing newline at
    ``endpos - 1``), so any head hit reaching the cut is re-checked against the
    real end of the text; if rejected, the head search continues past it under
    the same timeout budget so later valid matches are not missed, and an
    exhausted budget yields ``None`` (indeterminate) instead of ``False``.
    """
    text = text or ""
    if len(pattern) > _MAX_PATTERN_LEN:
        return None
    length = len(text)
    for pos, endpos in _search_spans(text):
        search_pos = pos
        deadline = time.monotonic() + _BOUNDED_SEARCH_TIMEOUT
        while search_pos <= endpos:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                found = _window_search(pattern, text, search_pos, endpos, timeout=remaining)
            except (regex.error, TimeoutError):
                return None
            if found is None:
                break
            at_cut = found.end() == endpos or (
                found.end() == endpos - 1 and text[endpos - 1] == "\n"
            )
            if endpos < length and at_cut:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    rechecked = _window_match(
                        pattern, text, found.start(), length, timeout=remaining
                    )
                except (regex.error, TimeoutError):
                    return None
                if rechecked is not None:
                    return True
                search_pos = found.start() + 1
                continue
            return True
    return False


# Slice comparison runs in C, so a long shared prefix or suffix costs a few
# memcmp-class calls instead of a Python-level loop over every character.
_TRIM_CHUNK_CHARS = 4096


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    matched = 0
    while matched < limit:
        step = min(_TRIM_CHUNK_CHARS, limit - matched)
        if a[matched : matched + step] != b[matched : matched + step]:
            break
        matched += step
    # Narrow the first differing chunk one character at a time.
    while matched < limit and a[matched] == b[matched]:
        matched += 1
    return matched


def _common_suffix_len(a: str, b: str, limit: int) -> int:
    la, lb = len(a), len(b)
    matched = 0
    while matched < limit:
        step = min(_TRIM_CHUNK_CHARS, limit - matched)
        a_tail = a[la - matched - step : la - matched]
        b_tail = b[lb - matched - step : lb - matched]
        if a_tail != b_tail:
            break
        matched += step
    while matched < limit and a[la - 1 - matched] == b[lb - 1 - matched]:
        matched += 1
    return matched


def _trim_common(a: str, b: str) -> tuple[str, str]:
    """Strip the shared prefix and suffix without a per-character loop.

    The scan used to compare every character in Python; on a long body that is
    identical apart from one edit, that was the most expensive part of
    evaluating ``min_diff_chars`` for it. Slice comparisons do the same work in
    C, one 4 KB chunk at a time.
    """
    limit = min(len(a), len(b))
    prefix = _common_prefix_len(a, b)
    suffix = _common_suffix_len(a, b, limit - prefix)
    a_mid = a[prefix : len(a) - suffix] if suffix else a[prefix:]
    b_mid = b[prefix : len(b) - suffix] if suffix else b[prefix:]
    return a_mid, b_mid


def _chunk_tokens(text: str) -> list[str]:
    return [text[i : i + _DIFF_CHUNK_CHARS] for i in range(0, len(text), _DIFF_CHUNK_CHARS)]


def _diff_tokens(text: str) -> list[str]:
    """Split large differing spans into bounded line/fixed-size tokens."""
    lines = text.splitlines(keepends=True)
    if 1 < len(lines) <= 1_000:
        return lines
    return _chunk_tokens(text)


def _exact_char_diff(a: str, b: str) -> int:
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    return sum(
        max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"
    )


def _tokenized_diff_count(
    a_mid: str,
    b_mid: str,
    *,
    use_chunks: bool = False,
    refine_budget: list[int] | None = None,
) -> int:
    budget = refine_budget if refine_budget is not None else [_MAX_REFINE_CHARS]
    a_toks = _chunk_tokens(a_mid) if use_chunks else _diff_tokens(a_mid)
    b_toks = _chunk_tokens(b_mid) if use_chunks else _diff_tokens(b_mid)
    matcher = difflib.SequenceMatcher(a=a_toks, b=b_toks, autojunk=False)
    total = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        seg_a = "".join(a_toks[i1:i2])
        seg_b = "".join(b_toks[j1:j2])
        if tag in ("delete", "insert"):
            total += max(len(seg_a), len(seg_b))
            continue
        mid_a, mid_b = _trim_common(seg_a, seg_b)
        if not mid_a and not mid_b:
            continue
        span = max(len(mid_a), len(mid_b))
        if span <= _EXACT_DIFF_CHARS and budget[0] >= span:
            budget[0] -= span
            total += _exact_char_diff(mid_a, mid_b)
        elif not use_chunks and span > _EXACT_DIFF_CHARS:
            total += _tokenized_diff_count(mid_a, mid_b, use_chunks=True, refine_budget=budget)
        else:
            total += span
    return total


def _changed_char_count(before: str, after: str) -> int:
    """Number of characters that actually differ between two snapshots.

    A plain length delta (``abs(len(a) - len(b))``) reports 0 for a same-size
    rewrite — including the common price case ``"USD 19.99" -> "USD 24.99"``,
    which would let ``min_diff_chars`` suppress a genuine price move. Counting
    the non-equal opcodes measures the real size of the edit instead.

    The shared prefix/suffix is trimmed on the *full* text before the size cap
    applies, so an edit at the tail of a long page (footer, price block) is
    still measured. Capping first compared two identical head windows and
    reported 0 changed characters for exactly those edits. ``_trim_common`` is
    one linear pass, which is cheaper than the diff it saves.
    """
    if before == after:
        return 0
    a_mid, b_mid = _trim_common(before or "", after or "")
    if not a_mid and not b_mid:
        return 0
    full_max_mid = max(len(a_mid), len(b_mid))
    a_mid = a_mid[:_MAX_DIFF_COMPARE_CHARS]
    b_mid = b_mid[:_MAX_DIFF_COMPARE_CHARS]
    truncated_tail = max(0, full_max_mid - _MAX_DIFF_COMPARE_CHARS)
    if max(len(a_mid), len(b_mid)) <= _EXACT_DIFF_CHARS:
        return _exact_char_diff(a_mid, b_mid) + truncated_tail
    return _tokenized_diff_count(a_mid, b_mid) + truncated_tail


def _visual_distance(before: str, after: str) -> int | None:
    """Perceptual (hamming) distance between two visual captures.

    Prefers the DCT pHash — the digest change detection compares — and only
    falls back to the legacy aHash for snapshots taken before pHash existed.
    Comparing on the aHash while detecting on the pHash suppressed real
    changes: an aHash barely moves on a text edit (1-2 bits), so any
    ``min_diff_chars`` above that silenced changes detection had just flagged.

    Returns *None* when neither digest is readable, so the caller can fall back
    to a generic size measure.
    """
    from app.services.visual import hamming_distance_hex, parse_visual_hash

    for key in ("phash", "ahash"):
        pa = parse_visual_hash(before, key)
        na = parse_visual_hash(after, key)
        if not pa or not na:
            continue
        try:
            return hamming_distance_hex(pa, na)
        except ValueError:
            # Corrupt digest — try the next one rather than reporting 0.
            continue
    return None


def _check_numeric_thresholds(
    monitor: Any,
    cfg: dict[str, Any],
    *,
    mode: str,
    prev_text: str,
    new_text: str,
    below_key: str,
    above_key: str,
    label: str,
    stock_check: bool = False,
) -> tuple[bool, str | None] | None:
    stock_flipped = False
    if stock_check and cfg.get("track_stock") and prev_text:
        prev_stock = prev_text.split(" · ", 1)[1].strip() if " · " in prev_text else ""
        new_stock = new_text.split(" · ", 1)[1].strip() if " · " in new_text else ""
        stock_flipped = prev_stock != new_stock
    if stock_flipped:
        return None

    new_val = parse_monitor_value(new_text, mode)
    if new_val is not None:
        if below_key in cfg:
            try:
                thresh = float(cfg[below_key])
                if not math.isfinite(thresh):
                    raise ValueError(f"{below_key} must be finite")
                if new_val >= thresh:
                    return False, f"{label} {new_val} not below {thresh}"
            except (ValueError, TypeError) as exc:
                _warn_invalid_threshold(monitor, below_key, cfg, exc)
        if above_key in cfg:
            try:
                thresh = float(cfg[above_key])
                if not math.isfinite(thresh):
                    raise ValueError(f"{above_key} must be finite")
                if new_val <= thresh:
                    return False, f"{label} {new_val} not above {thresh}"
            except (ValueError, TypeError) as exc:
                _warn_invalid_threshold(monitor, above_key, cfg, exc)

    if "percent_change" in cfg and (not stock_check or prev_text):
        try:
            pct = float(cfg["percent_change"])
            if not math.isfinite(pct):
                raise ValueError("percent_change must be finite")
            old_val = parse_monitor_value(prev_text, mode)
            if new_val is not None and old_val is not None and old_val != 0:
                change_pct = abs(new_val - old_val) / abs(old_val) * 100
                if change_pct < pct:
                    return False, f"{label} change {change_pct:.1f}% < {pct}%"
        except (ValueError, TypeError, ZeroDivisionError) as exc:
            _warn_invalid_threshold(monitor, "percent_change", cfg, exc)
    return None


def parse_monitor_value(text: str, mode: str) -> float | None:
    """Numeric value of a snapshot's normalized text for chartable modes.

    ``product_price`` reuses the price-token parser; ``json_field`` parses a
    bare number. Returns *None* for other modes or unparsable text.
    """
    if mode == "json_field":
        try:
            val = float((text or "").strip())
            return val if math.isfinite(val) else None
        except (ValueError, TypeError):
            return None
    if mode != "product_price":
        return None
    import re as _re

    from app.services.extract import _normalize_amount

    price_segment = (text or "").split(" · ", 1)[0]
    nums = _re.findall(r"[0-9][0-9.,]*", price_segment)
    for candidate in reversed(nums):
        parsed = _normalize_amount(candidate)
        if parsed is not None:
            try:
                val = float(parsed)
                if math.isfinite(val):
                    return val
            except ValueError:
                continue
    return None


def _warn_invalid_threshold(monitor: Any, key: str, cfg: dict[str, Any], exc: Exception) -> None:
    """Log a stored alert_config value runtime parsing could not use."""
    logger.warning(
        "alert_config_invalid_value monitor_id=%s key=%s value=%r error=%s",
        getattr(monitor, "id", None),
        key,
        cfg.get(key),
        exc,
    )


def should_alert(
    monitor: Any,
    prev_text: str,
    new_text: str,
    items_before: list[str] | None = None,
    items_after: list[str] | None = None,
) -> tuple[bool, str | None]:
    """Evaluate alert_config thresholds. Returns (should_alert, reason_if_suppressed).

    If no alert_config is set, always returns (True, None) — any hash difference alerts.
    Supports:
      - price_below / price_above (float) for product_price
      - value_below / value_above (float) for json_field
      - percent_change (float) — minimum % change to alert
      - min_diff_chars (int) — minimum character difference (for visual mode:
        the minimum perceptual distance: pHash, aHash for legacy snapshots)
      - regex_must_match (str) — new_text must match regex to alert
      - regex_must_not_match (str) — suppress if matches
      - list_min_added / list_min_removed (int) for list modes
    """
    cfg: dict[str, Any] = getattr(monitor, "alert_config", None) or {}
    if not cfg:
        return True, None

    mode = getattr(monitor, "mode", "page_content")

    # Price thresholds & JSON field numeric thresholds
    if mode == "product_price":
        res = _check_numeric_thresholds(
            monitor,
            cfg,
            mode="product_price",
            prev_text=prev_text,
            new_text=new_text,
            below_key="price_below",
            above_key="price_above",
            label="price",
            stock_check=True,
        )
        if res is not None:
            return res

    if mode == "json_field":
        res = _check_numeric_thresholds(
            monitor,
            cfg,
            mode="json_field",
            prev_text=prev_text,
            new_text=new_text,
            below_key="value_below",
            above_key="value_above",
            label="value",
        )
        if res is not None:
            return res

    # List thresholds
    if mode in LIST_DIFF_MODES:
        try:
            before = items_before if items_before is not None else items_from_normalized(prev_text)
            after = items_after if items_after is not None else items_from_normalized(new_text)
            ld = diff_lists(before, after, mode=mode)
            if "list_min_added" in cfg:
                need = int(cfg["list_min_added"])
                if len(ld.added) < need:
                    return False, f"only {len(ld.added)} added < {need}"
            if "list_min_removed" in cfg:
                need = int(cfg["list_min_removed"])
                if len(ld.removed) < need:
                    return False, f"only {len(ld.removed)} removed < {need}"
        except Exception as exc:
            # A stored list rule from before schema validation may be bad;
            # never swallow it without a trace.
            logger.warning(
                "alert_config_list_rule_failed monitor_id=%s error=%s",
                getattr(monitor, "id", None),
                exc,
            )

    # Generic diff size threshold
    changed_chars: int | None = None
    if "min_diff_chars" in cfg:
        try:
            need = int(cfg["min_diff_chars"])
            diff_len: int | None
            if mode == "visual":
                # Visual snapshots carry hashes, not text — the meaningful
                # "size of the change" is the perceptual distance. Without a
                # readable digest there is nothing comparable: skip the
                # threshold rather than counting characters in a hash string.
                diff_len = _visual_distance(prev_text, new_text)
            else:
                changed_chars = _changed_char_count(prev_text, new_text)
                diff_len = changed_chars
            if diff_len is not None and diff_len < need:
                unit = "bits" if mode == "visual" else "chars"
                return False, f"diff {diff_len} {unit} < {need}"
        except (ValueError, TypeError) as exc:
            _warn_invalid_threshold(monitor, "min_diff_chars", cfg, exc)

    if "percent_change" in cfg and mode == "page_content":
        try:
            pct = float(cfg["percent_change"])
            if not math.isfinite(pct):
                raise ValueError("percent_change must be finite")
            # Measure edited characters, not just the difference in total lengths.
            if changed_chars is None:
                changed_chars = _changed_char_count(prev_text, new_text)
            max_len = max(len(prev_text), len(new_text), 1)
            change_pct = changed_chars / max_len * 100
            if change_pct < pct:
                return False, f"edited content {change_pct:.1f}% < {pct}%"
        except (ValueError, TypeError, ZeroDivisionError) as exc:
            _warn_invalid_threshold(monitor, "percent_change", cfg, exc)

    # Regex filters
    # Visual snapshots are hash strings, not page text — a content regex can
    # never match them, so applying one would silently suppress every alert.
    if mode != "visual":
        if "regex_must_match" in cfg:
            result = _bounded_search(str(cfg["regex_must_match"]), new_text)
            if result is False or result is None:
                return False, f"new content does not match {cfg['regex_must_match']}"
        if "regex_must_not_match" in cfg:
            result = _bounded_search(str(cfg["regex_must_not_match"]), new_text)
            if result is None:
                # Oversized/unparseable/timed-out exclusion cannot be trusted:
                # suppress with an explicit reason, never fail open silently.
                return (
                    False,
                    f"excluded regex could not be evaluated: {cfg['regex_must_not_match']}",
                )
            if result:
                return False, f"new content matches excluded {cfg['regex_must_not_match']}"
        if "keyword_must_include" in cfg or "keyword_must_exclude" in cfg:
            lowered = (new_text or "").lower()
            if "keyword_must_include" in cfg:
                terms = [
                    k.strip().lower()
                    for k in str(cfg["keyword_must_include"]).split(",")
                    if k.strip()
                ]
                if not terms:
                    return (
                        False,
                        f"invalid empty keyword_must_include rule: {cfg['keyword_must_include']}",
                    )
                if not any(t in lowered for t in terms):
                    return False, f"new content missing keyword: {cfg['keyword_must_include']}"
            if "keyword_must_exclude" in cfg:
                terms = [
                    k.strip().lower()
                    for k in str(cfg["keyword_must_exclude"]).split(",")
                    if k.strip()
                ]
                matched = next((t for t in terms if t in lowered), None)
                if matched is not None:
                    return False, f"new content matches excluded keyword: {matched}"

    return True, None


def check_rate_limits(
    session: Any, monitor: Any, exclude_change_id: Any = None
) -> tuple[bool, str | None]:
    """Cooldown + flapping guard, driven by ``alert_config``.

    Supported keys (all optional, all opt-in):

    - ``cooldown_minutes`` — after a signal alert, skip notifications for this
      many minutes. The change is still recorded in the inbox; only the
      outbound notify is skipped.
    - ``flap_window_minutes`` + ``flap_max_alerts`` — when at least
      ``flap_max_alerts`` signal changes fired inside the last
      ``flap_window_minutes`` minutes, the monitor is flapping between states;
      skip notifications until it settles.

    Returns ``(allowed, reason_if_suppressed)``. Fails open (allows) on any
    error or missing/invalid config — alerting must never silently die.
    """
    try:
        cfg: dict[str, Any] = getattr(monitor, "alert_config", None) or {}
        cooldown = _positive_float(cfg.get("cooldown_minutes"))
        flap_window = _positive_float(cfg.get("flap_window_minutes"))
        flap_max = _positive_int(cfg.get("flap_max_alerts"))
        if not cooldown and not (flap_window and flap_max):
            return True, None

        from datetime import UTC, datetime, timedelta

        from sqlalchemy import func, or_, select

        from app.models import ChangeEvent, NotificationOutbox, WebhookDelivery
        from app.models.entities import OutboxStatus

        now = datetime.now(UTC)
        monitor_id = getattr(monitor, "id", None)
        workspace_id = getattr(monitor, "workspace_id", None)

        def _recent_signal_count(since: datetime, *, include_excluded: bool = False) -> int:
            q = (
                select(func.count())
                .select_from(ChangeEvent)
                .where(
                    ChangeEvent.monitor_id == monitor_id,
                    ChangeEvent.is_noise.is_(False),
                    ChangeEvent.created_at >= since,
                )
            )
            if exclude_change_id is not None and not include_excluded:
                q = q.where(ChangeEvent.id != exclude_change_id)
            return int(session.scalar(q) or 0)

        if cooldown:
            cutoff = now - timedelta(minutes=cooldown)
            # Base cooldown on non-failed outbound notifications so suppressed
            # or failed alerts do not silence the next real notification.
            cooldown_q = (
                select(func.count())
                .select_from(NotificationOutbox)
                .join(ChangeEvent, NotificationOutbox.change_event_id == ChangeEvent.id)
                .where(
                    ChangeEvent.monitor_id == monitor_id,
                    ChangeEvent.is_noise.is_(False),
                    NotificationOutbox.status != OutboxStatus.FAILED.value,
                    NotificationOutbox.created_at >= cutoff,
                )
            )
            if exclude_change_id is not None:
                cooldown_q = cooldown_q.where(ChangeEvent.id != exclude_change_id)
            if int(session.scalar(cooldown_q) or 0) > 0:
                return False, f"cooldown active ({cooldown:g} min quiet period)"
            if workspace_id is not None:
                # Workspaces with webhooks and no channels only write WebhookDelivery rows.
                webhook_cooldown_q = (
                    select(func.count())
                    .select_from(WebhookDelivery)
                    .where(
                        WebhookDelivery.workspace_id == workspace_id,
                        WebhookDelivery.event_type == "change.detected",
                        WebhookDelivery.status != "failed",
                        WebhookDelivery.created_at >= cutoff,
                        WebhookDelivery.payload["monitor_id"].as_string() == str(monitor_id),
                    )
                )
                if exclude_change_id is not None:
                    webhook_cooldown_q = webhook_cooldown_q.where(
                        or_(
                            WebhookDelivery.payload["change_id"].as_string().is_(None),
                            WebhookDelivery.payload["change_id"].as_string()
                            != str(exclude_change_id),
                        )
                    )
                if int(session.scalar(webhook_cooldown_q) or 0) > 0:
                    return False, f"cooldown active ({cooldown:g} min quiet period)"

        if flap_window and flap_max:
            cutoff = now - timedelta(minutes=flap_window)
            # Docs: suppress when *at least* flap_max_alerts signal changes
            # fired in the window — including the change being evaluated.
            hits = _recent_signal_count(cutoff, include_excluded=True)
            if hits >= flap_max:
                return (
                    False,
                    f"flapping: {hits} alerts in last {flap_window:g} min "
                    f"(limit {flap_max}); notifications bundled until settled",
                )

        return True, None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "check_rate_limits_failed monitor_id=%s error=%s",
            getattr(monitor, "id", None),
            exc,
        )
        return True, None


def _positive_float(v: Any) -> float | None:
    try:
        f = float(v)
    except (ValueError, TypeError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def _positive_int(v: Any) -> int | None:
    try:
        i = int(v)
    except (ValueError, TypeError):
        return None
    return i if i > 0 else None
