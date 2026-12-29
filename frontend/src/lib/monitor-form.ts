import { isReadmeMode, requiresSelector } from "@/lib/modes";
import type { MonitorMode } from "@/lib/types";

export const DEFAULT_MIN_INTERVAL_MIN = 15;
export const MAX_INTERVAL_MIN = 24 * 60; // once a day

export const DEFAULT_TIMEOUT_SEC = 30;
export const MIN_TIMEOUT_SEC = 5;
export const MAX_TIMEOUT_SEC = 120;

export const MAX_TAGS = 10;
export const MAX_TAG_LEN = 64;
const MAX_HEADER_VALUE_LEN = 2048;

export const IGNORE_PRESETS: Record<string, string[]> = {
	cookies: [
		".cookie-banner",
		"#cookie-consent",
		"[class*='cookie']",
		"#onetrust-banner-sdk",
	],
	ads: [".ads", ".ad-slot", "[id*='google_ads']", "iframe[src*='doubleclick']"],
	chat: [
		".intercom-lightweight-app",
		"#hubspot-messages-iframe-container",
		"[class*='chat-widget']",
	],
};

export function normalizeUrl(input: string, mode?: MonitorMode): string {
	const trimmed = input.trim();
	if (!trimmed) return "";
	if (/^https?:\/\//i.test(trimmed)) return trimmed;
	// Preserve explicit non-http(s) schemes instead of prefixing https:// onto them
	if (/^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed) || /^(?:javascript|data|vbscript|blob|mailto|file):/i.test(trimmed)) {
		return trimmed;
	}
	// readme shorthand like owner/repo must stay as-is
	if (mode && isReadmeMode(mode) && /^[\w.\-]+\/[\w.\-]+$/.test(trimmed)) return trimmed;
	return `https://${trimmed}`;
}

/** Parse an interval input; returns null when the value is not usable yet. */
export function parseInterval(raw: string): number | null {
	const n = Number(raw);
	if (!raw.trim() || !Number.isFinite(n)) return null;
	return Math.round(n);
}

export function intervalError(
	minutes: number | null,
	minInterval: number = DEFAULT_MIN_INTERVAL_MIN,
): string | null {
	if (minutes == null) return "Enter a check interval in minutes.";
	if (minutes < minInterval) return `Minimum interval is ${minInterval} minutes.`;
	if (minutes > MAX_INTERVAL_MIN) {
		return `Maximum interval is ${MAX_INTERVAL_MIN} minutes (24h).`;
	}
	return null;
}

export function parseTimeout(raw: string): number | null {
	const n = Number(raw);
	if (!raw.trim() || !Number.isFinite(n)) return null;
	return Math.round(n);
}

export function timeoutError(
	raw: string,
	{ allowEmpty = false }: { allowEmpty?: boolean } = {},
): string | null {
	if (!raw.trim()) {
		return allowEmpty ? null : "Enter a request timeout in seconds.";
	}
	const seconds = parseTimeout(raw);
	if (seconds == null || seconds < MIN_TIMEOUT_SEC || seconds > MAX_TIMEOUT_SEC) {
		return `Timeout must be between ${MIN_TIMEOUT_SEC} and ${MAX_TIMEOUT_SEC} seconds.`;
	}
	return null;
}

/** Normalize comma-separated tags matching backend normalize_tags (max 10, lowercase, deduped). */
export function parseTagsInput(raw: string): string[] | null {
	const seen: string[] = [];
	for (const part of raw.split(",")) {
		const tag = part.trim().toLowerCase().slice(0, MAX_TAG_LEN);
		if (tag && !seen.includes(tag)) {
			seen.push(tag);
		}
	}
	const trimmed = seen.slice(0, MAX_TAGS);
	return trimmed.length > 0 ? trimmed : null;
}

export function formatTagsInput(tags?: string[] | null): string {
	return (tags ?? []).join(", ");
}

export function parseLinesInput(raw: string): string[] {
	return raw
		.split("\n")
		.map((s) => s.trim())
		.filter(Boolean);
}

export function applyIgnorePreset(currentRaw: string, presetSelectors: string[]): string {
	const cur = new Set(parseLinesInput(currentRaw));
	for (const sel of presetSelectors) {
		cur.add(sel);
	}
	return [...cur].join("\n");
}

const FORBIDDEN_REQUEST_HEADERS = new Set([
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
]);

export function parseHeadersInput(raw: string): {
	headers: Record<string, string> | null;
	error: string | null;
} {
	const lines = parseLinesInput(raw);
	if (lines.length === 0) return { headers: null, error: null };
	if (lines.length > 10) {
		return { headers: null, error: "At most 10 custom headers allowed." };
	}
	const out: Record<string, string> = {};
	const seenLower = new Set<string>();
	for (const line of lines) {
		const sep = line.indexOf(":");
		if (sep <= 0) {
			return { headers: null, error: `Invalid header line "${line}". Use "Header: Value".` };
		}
		const name = line.slice(0, sep).trim();
		const val = line.slice(sep + 1).trim();
		if (!name || !/^[A-Za-z0-9-]+$/.test(name) || name.length > 64) {
			return { headers: null, error: `Invalid header name "${name}".` };
		}
		const low = name.toLowerCase();
		if (FORBIDDEN_REQUEST_HEADERS.has(low)) {
			return { headers: null, error: `Header "${name}" cannot be overridden.` };
		}
		if (seenLower.has(low)) {
			return { headers: null, error: `Duplicate header "${name}".` };
		}
		if (val.length > MAX_HEADER_VALUE_LEN || /[\r\n\0]/.test(val)) {
			return { headers: null, error: `Invalid value for header "${name}".` };
		}
		seenLower.add(low);
		out[name] = val;
	}
	return { headers: out, error: null };
}

export interface ValidatedMonitorFields {
	interval: number;
	timeout: number | null;
	finalUrl: string;
	headers: Record<string, string> | null;
	ignoreSelectors: string[];
	ignoreRegexes: string[];
}

export function validateMonitorSubmission({
	url,
	mode,
	cssSelector,
	intervalRaw,
	minInterval,
	timeoutRaw,
	allowEmptyTimeout = false,
	headersRaw,
	parseHeaders = true,
	ignoreSelectorsRaw,
	ignoreRegexesRaw,
}: {
	url: string;
	mode: MonitorMode;
	cssSelector: string | null;
	intervalRaw: string;
	minInterval: number;
	timeoutRaw: string;
	allowEmptyTimeout?: boolean;
	headersRaw: string;
	parseHeaders?: boolean;
	ignoreSelectorsRaw: string;
	ignoreRegexesRaw: string;
}):
	| { ok: true; data: ValidatedMonitorFields }
	| { ok: false; error: string; focusId?: string } {
	const interval = parseInterval(intervalRaw);
	const intervalProblem = intervalError(interval, minInterval);
	if (intervalProblem) {
		return { ok: false, error: intervalProblem, focusId: "interval" };
	}
	const timeoutProblem = timeoutError(timeoutRaw, { allowEmpty: allowEmptyTimeout });
	if (timeoutProblem) {
		return { ok: false, error: timeoutProblem, focusId: "timeoutSeconds" };
	}
	const timeout = timeoutRaw.trim() ? parseTimeout(timeoutRaw) : null;
	const finalUrl = normalizeUrl(url, mode);
	if (!finalUrl) {
		return { ok: false, error: "A valid URL is required.", focusId: "url" };
	}
	if (requiresSelector(mode) && !cssSelector?.trim()) {
		return {
			ok: false,
			error:
				mode === "list_items"
					? "List items mode requires a CSS selector."
					: "JSON field mode requires a JSON path.",
			focusId: "listSelector",
		};
	}
	const parsedHeaders =
		mode === "json_field" && parseHeaders
			? parseHeadersInput(headersRaw)
			: { headers: null, error: null };
	if (parsedHeaders.error) {
		return { ok: false, error: parsedHeaders.error };
	}
	return {
		ok: true,
		data: {
			interval: interval!,
			timeout,
			finalUrl,
			headers: parsedHeaders.headers,
			ignoreSelectors: parseLinesInput(ignoreSelectorsRaw),
			ignoreRegexes: parseLinesInput(ignoreRegexesRaw),
		},
	};
}

