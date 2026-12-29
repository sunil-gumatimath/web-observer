import type { MonitorMode } from "@/lib/types";

export type ThresholdConfig = Record<string, unknown>;

export type ThresholdKey =
	| "price_below"
	| "price_above"
	| "track_stock"
	| "value_below"
	| "value_above"
	| "percent_change"
	| "list_min_added"
	| "list_min_removed"
	| "min_diff_chars"
	| "keyword_must_include"
	| "keyword_must_exclude"
	| "regex_must_match"
	| "regex_must_not_match"
	| "cooldown_minutes"
	| "flap_window_minutes"
	| "flap_max_alerts";

const ALL_THRESHOLD_KEYS: ThresholdKey[] = [
	"price_below",
	"price_above",
	"track_stock",
	"value_below",
	"value_above",
	"percent_change",
	"list_min_added",
	"list_min_removed",
	"min_diff_chars",
	"keyword_must_include",
	"keyword_must_exclude",
	"regex_must_match",
	"regex_must_not_match",
	"cooldown_minutes",
	"flap_window_minutes",
	"flap_max_alerts",
];

/** Fields valid for each mode — mirrors backend/app/services/conditional.py. */
export function keysForMode(mode: MonitorMode): ThresholdKey[] {
	const keys: ThresholdKey[] = [];
	if (mode === "product_price") {
		keys.push("track_stock", "price_below", "price_above", "percent_change");
	} else if (mode === "json_field") {
		keys.push("value_below", "value_above", "percent_change");
	} else if (mode === "page_content") {
		keys.push("percent_change");
	} else if (
		mode === "list_items" ||
		mode === "site_links" ||
		mode === "rss_feed" ||
		mode === "security_scan" ||
		mode === "html_meta"
	) {
		keys.push("list_min_added", "list_min_removed");
	}
	// Common to every mode.
	keys.push(
		"min_diff_chars",
		"keyword_must_include",
		"keyword_must_exclude",
		"regex_must_match",
		"regex_must_not_match",
		"cooldown_minutes",
		"flap_window_minutes",
		"flap_max_alerts",
	);
	// Visual snapshots are hash strings, not page text — text rules can
	// never match them, so they are not offered for this mode.
	if (mode === "visual") {
		return keys.filter(
			(k) =>
				k !== "keyword_must_include" &&
				k !== "keyword_must_exclude" &&
				k !== "regex_must_match" &&
				k !== "regex_must_not_match",
		);
	}
	return keys;
}

export function toDrafts(
	value: ThresholdConfig | null,
): Record<ThresholdKey, string> {
	const drafts = {} as Record<ThresholdKey, string>;
	for (const key of ALL_THRESHOLD_KEYS) {
		const v = value?.[key];
		drafts[key] = v === undefined || v === null ? "" : String(v);
	}
	return drafts;
}

export function isValidRegex(pattern: string): boolean {
	try {
		new RegExp(pattern);
		return true;
	} catch {
		return false;
	}
}

/** Minimum accepted numeric values — mirrors backend/app/schemas.py. */
const NUMERIC_FIELD_MIN: Partial<Record<ThresholdKey, number>> = {
	price_below: 0,
	price_above: 0,
	value_below: 0,
	value_above: 0,
	percent_change: 0,
	list_min_added: 0,
	list_min_removed: 0,
	min_diff_chars: 0,
	cooldown_minutes: 0,
	flap_window_minutes: 0,
	flap_max_alerts: 1,
};

/** Returns the number for a draft, or null when it is not a usable value. */
export function parseNumericDraft(
	raw: string,
	integer: boolean,
	min?: number,
): number | null {
	if (raw.trim() === "") return null;
	const n = Number(raw.trim());
	if (!Number.isFinite(n)) return null;
	if (integer && !Number.isInteger(n)) return null;
	if (min !== undefined && n < min) return null;
	return n;
}
/**
 * Pure draft application for numeric fields.
 * Returns the next config to propagate, or null when the input must stay
 * local (blank-but-absent, or intermediate/invalid like "abc").
 */
export function applyNumericDraft(
	key: ThresholdKey,
	raw: string,
	integer: boolean,
	current: ThresholdConfig | null,
	min: number | undefined = NUMERIC_FIELD_MIN[key],
): ThresholdConfig | null {
	if (raw.trim() === "") {
		if (current && key in current) {
			const next = { ...current };
			delete next[key];
			return next;
		}
		return null;
	}
	const n = parseNumericDraft(raw, integer, min);
	if (n === null) return null;
	if (current?.[key] === n) return null;
	return { ...(current ?? {}), [key]: n };
}

/** Pure draft application for regex/keyword fields. Pass validateRegex=false for plain text. */
export function applyPatternDraft(
	key: ThresholdKey,
	raw: string,
	current: ThresholdConfig | null,
	validateRegex = true,
): ThresholdConfig | null {
	const isKeywordList =
		key === "keyword_must_include" || key === "keyword_must_exclude";
	const isBlank = validateRegex
		? raw === ""
		: isKeywordList
			? raw.split(",").every((token) => token.trim() === "")
			: raw.trim() === "";
	if (isBlank) {
		if (current && key in current) {
			const next = { ...current };
			delete next[key];
			return next;
		}
		return null;
	}
	if (validateRegex && !isValidRegex(raw)) return null;
	if (current?.[key] === raw) return null;
	return { ...(current ?? {}), [key]: raw };
}

/** Toggle a boolean rule inside alert_config cleanly (removes key when false). */
export function applyBoolDraft(
	key: ThresholdKey,
	checked: boolean,
	current: ThresholdConfig | null,
): ThresholdConfig {
	const next = { ...(current ?? {}) };
	if (checked) {
		next[key] = true;
	} else {
		delete next[key];
	}
	return next;
}

