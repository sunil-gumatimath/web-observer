import { isReadmeMode } from "@/lib/modes";
import type { MonitorMode } from "@/lib/types";

export const DEFAULT_MIN_INTERVAL_MIN = 15;
export const MAX_INTERVAL_MIN = 24 * 60; // once a day

export const DEFAULT_TIMEOUT_SEC = 30;
export const MIN_TIMEOUT_SEC = 5;
export const MAX_TIMEOUT_SEC = 120;

export const MAX_TAGS = 10;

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
		const tag = part.trim().toLowerCase();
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
