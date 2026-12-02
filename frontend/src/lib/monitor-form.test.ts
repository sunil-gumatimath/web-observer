import { describe, expect, it } from "vitest";
import {
	applyIgnorePreset,
	formatTagsInput,
	IGNORE_PRESETS,
	intervalError,
	normalizeUrl,
	parseInterval,
	parseTagsInput,
	parseTimeout,
	timeoutError,
} from "@/lib/monitor-form";

describe("monitor-form helpers (#118)", () => {
	it("validates intervals against dynamic workspace minimum", () => {
		expect(intervalError(parseInterval(""), 5)).toBe("Enter a check interval in minutes.");
		expect(intervalError(4, 5)).toBe("Minimum interval is 5 minutes.");
		expect(intervalError(5, 5)).toBeNull();
		expect(intervalError(10, 15)).toBe("Minimum interval is 15 minutes.");
		expect(intervalError(1441, 15)).toBe("Maximum interval is 1440 minutes (24h).");
	});

	it("validates timeout_seconds bounds and allowEmpty option", () => {
		expect(timeoutError("")).toBe("Enter a request timeout in seconds.");
		expect(timeoutError("", { allowEmpty: true })).toBeNull();
		expect(timeoutError("4")).toBe("Timeout must be between 5 and 120 seconds.");
		expect(timeoutError("121")).toBe("Timeout must be between 5 and 120 seconds.");
		expect(timeoutError("30")).toBeNull();
		expect(parseTimeout(" 45 ")).toBe(45);
	});

	it("normalizes, deduplicates, and caps tags at 10", () => {
		expect(parseTagsInput("  ")).toBeNull();
		expect(parseTagsInput("Pricing, pricing, Competitor, , Tier-1")).toEqual([
			"pricing",
			"competitor",
			"tier-1",
		]);
		const twelve = Array.from({ length: 12 }, (_, i) => `tag-${i + 1}`).join(", ");
		expect(parseTagsInput(twelve)).toHaveLength(10);
		expect(formatTagsInput(["pricing", "tier-1"])).toBe("pricing, tier-1");
		expect(formatTagsInput(null)).toBe("");
	});

	it("normalizes URLs while preserving readme shorthands", () => {
		expect(normalizeUrl("example.com/pricing", "page_content")).toBe(
			"https://example.com/pricing",
		);
		expect(normalizeUrl("vercel/next.js", "readme")).toBe("vercel/next.js");
	});

	it("merges IGNORE_PRESETS without duplicating existing lines", () => {
		const initial = ".cookie-banner\n.custom-ad";
		const merged = applyIgnorePreset(initial, IGNORE_PRESETS.cookies);
		const lines = merged.split("\n");
		expect(lines.filter((l) => l === ".cookie-banner")).toHaveLength(1);
		expect(lines).toContain(".custom-ad");
		expect(lines).toContain("#cookie-consent");
	});
});
