"use client";

import { useEffect, useRef, useState } from "react";
import { Input, Label } from "@/components/ui";
import {
	applyBoolDraft,
	applyNumericDraft,
	applyPatternDraft,
	isValidRegex,
	keysForMode,
	parseNumericDraft,
	toDrafts,
} from "@/lib/thresholds";
import type { ThresholdConfig, ThresholdKey } from "@/lib/thresholds";
import type { MonitorMode } from "@/lib/types";

type FieldKind = "float" | "int" | "regex" | "text" | "bool";

interface FieldMeta {
	key: ThresholdKey;
	label: string | ((mode: MonitorMode) => string);
	placeholder?: string | ((mode: MonitorMode) => string);
	help: string | ((mode: MonitorMode) => string);
	kind: FieldKind;
	min?: string;
	step?: string;
}

const FIELD_META: Record<ThresholdKey, FieldMeta> = {
	track_stock: {
		key: "track_stock",
		label: "Track stock availability",
		help: "Detect In stock / Out of stock / Pre-order changes alongside the price.",
		kind: "bool",
	},
	price_below: {
		key: "price_below",
		label: "Alert when price drops below",
		placeholder: "e.g. 49.99",
		help: "Only alert when the detected price is below this amount.",
		kind: "float",
		min: "0",
		step: "any",
	},
	price_above: {
		key: "price_above",
		label: "Alert when price rises above",
		placeholder: "e.g. 199.99",
		help: "Only alert when the detected price is above this amount.",
		kind: "float",
		min: "0",
		step: "any",
	},
	value_below: {
		key: "value_below",
		label: "Alert when value drops below",
		placeholder: "e.g. 49.99",
		help: "Only alert when the watched value is below this amount.",
		kind: "float",
		min: "0",
		step: "any",
	},
	value_above: {
		key: "value_above",
		label: "Alert when value rises above",
		placeholder: "e.g. 199.99",
		help: "Only alert when the watched value is above this amount.",
		kind: "float",
		min: "0",
		step: "any",
	},
	percent_change: {
		key: "percent_change",
		label: "Minimum change (%)",
		placeholder: "e.g. 5",
		help: (mode) =>
			mode === "product_price"
				? "Only alert when the price moves by at least this percent since the last check."
				: mode === "json_field"
					? "Only alert when the watched value moves by at least this percent."
					: "Only alert when at least this share of the content was edited.",
		kind: "float",
		min: "0",
		step: "any",
	},
	list_min_added: {
		key: "list_min_added",
		label: "Min. items added",
		placeholder: "e.g. 1",
		help: "Only alert when at least this many items were added.",
		kind: "int",
		min: "0",
		step: "1",
	},
	list_min_removed: {
		key: "list_min_removed",
		label: "Min. items removed",
		placeholder: "e.g. 1",
		help: "Only alert when at least this many items were removed.",
		kind: "int",
		min: "0",
		step: "1",
	},
	min_diff_chars: {
		key: "min_diff_chars",
		label: (mode) =>
			mode === "visual"
				? "Visual threshold (pHash distance)"
				: "Min. changed characters",
		placeholder: (mode) => (mode === "visual" ? "e.g. 8" : "e.g. 50"),
		help: (mode) =>
			mode === "visual"
				? "Ignore tiny visual changes — only alert when the perceptual screenshot difference exceeds this distance (0–256, default 8; larger = fewer alerts)."
				: "Ignore tiny edits — only alert when the change is at least this large.",
		kind: "int",
		min: "0",
		step: "1",
	},
	keyword_must_include: {
		key: "keyword_must_include",
		label: "Must include keywords",
		placeholder: "e.g. in stock, available",
		help: "Only alert when new content contains any of these comma-separated phrases (case-insensitive).",
		kind: "text",
	},
	keyword_must_exclude: {
		key: "keyword_must_exclude",
		label: "Ignore if contains keywords",
		placeholder: "e.g. beta, draft",
		help: "Skip alerting if new content contains any of these comma-separated phrases.",
		kind: "text",
	},
	regex_must_match: {
		key: "regex_must_match",
		label: "New content must match",
		placeholder: "e.g. \\bprice\\b",
		help: "Only alert when the new content matches this pattern.",
		kind: "regex",
	},
	regex_must_not_match: {
		key: "regex_must_not_match",
		label: "New content must not match",
		placeholder: "e.g. \\bout of stock\\b",
		help: "Skip the alert when the new content matches this pattern.",
		kind: "regex",
	},
	cooldown_minutes: {
		key: "cooldown_minutes",
		label: "Quiet period after alert (min)",
		placeholder: "e.g. 180",
		help: "After an alert, skip further notifications for this many minutes. Changes are still recorded.",
		kind: "float",
		min: "0",
		step: "any",
	},
	flap_window_minutes: {
		key: "flap_window_minutes",
		label: "Flap window (min)",
		placeholder: "e.g. 60",
		help: "Look-back window for flapping detection — use together with max alerts.",
		kind: "float",
		min: "0",
		step: "any",
	},
	flap_max_alerts: {
		key: "flap_max_alerts",
		label: "Max alerts in flap window",
		placeholder: "e.g. 3",
		help: "Bundle notifications when this many alerts fire inside the flap window (page flipping between states).",
		kind: "int",
		min: "1",
		step: "1",
	},
};

function resolveMetaText(
	value: string | ((mode: MonitorMode) => string) | undefined,
	mode: MonitorMode,
): string | undefined {
	return typeof value === "function" ? value(mode) : value;
}

function helpFor(meta: FieldMeta, mode: MonitorMode): string {
	return resolveMetaText(meta.help, mode) ?? "";
}

/**
 * Per-mode alert threshold editor backed by `monitor.alert_config`.
 * Empty (all blank) means alert on any change. Invalid input stays local:
 * it shows an inline error and is never propagated via onChange.
 */
export function ThresholdEditor({
	mode,
	value,
	onChange,
}: {
	mode: MonitorMode;
	value: ThresholdConfig | null;
	onChange: (next: ThresholdConfig) => void;
}) {
	const [drafts, setDrafts] = useState<Record<ThresholdKey, string>>(() =>
		toDrafts(value),
	);
	const lastEmitted = useRef<string | null>(null);

	// Resync drafts when the parent value changes externally (e.g. the
	// monitor finished loading). Echoes of our own onChange calls (tracked
	// via lastEmitted) are skipped so in-progress typing like "1." is kept.
	const fingerprintValue = JSON.stringify(value ?? null);
	useEffect(() => {
		if (fingerprintValue !== lastEmitted.current) {
			setDrafts(toDrafts(value));
		}
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [fingerprintValue]);

	function commit(next: ThresholdConfig) {
		lastEmitted.current = JSON.stringify(next);
		onChange(next);
	}

	function setNumeric(key: ThresholdKey, raw: string, integer: boolean) {
		setDrafts((d) => (d[key] === raw ? d : { ...d, [key]: raw }));
		const minStr = FIELD_META[key].min;
		const minVal = minStr !== undefined ? Number(minStr) : undefined;
		const next = applyNumericDraft(key, raw, integer, value, minVal);
		if (next) commit(next);
	}

	function setPattern(key: ThresholdKey, raw: string, validateRegex = true) {
		setDrafts((d) => (d[key] === raw ? d : { ...d, [key]: raw }));
		const next = applyPatternDraft(key, raw, value, validateRegex);
		if (next) commit(next);
	}

	function setBool(key: ThresholdKey, checked: boolean) {
		setDrafts((d) => ({ ...d, [key]: checked ? "true" : "" }));
		commit(applyBoolDraft(key, checked, value));
	}

	function numericError(key: ThresholdKey, integer: boolean): string | null {
		const raw = drafts[key];
		if (raw.trim() === "") return null;
		const minStr = FIELD_META[key].min;
		const minVal = minStr !== undefined ? Number(minStr) : undefined;
		if (parseNumericDraft(raw, integer, minVal) !== null) return null;
		return minVal !== undefined
			? `Enter a valid number (at least ${minVal}).`
			: "Enter a valid number.";
	}

	function patternError(key: ThresholdKey): string | null {
		const raw = drafts[key];
		if (FIELD_META[key].kind === "text") {
			if (
				(key === "keyword_must_include" || key === "keyword_must_exclude") &&
				raw.trim() !== "" &&
				raw.split(",").every((token) => token.trim() === "")
			) {
				return "Enter at least one keyword.";
			}
			return null;
		}
		if (FIELD_META[key].kind !== "regex") return null;
		if (raw === "") return null;
		return isValidRegex(raw) ? null : "Invalid regular expression.";
	}

	const keys = keysForMode(mode);
	const boolKeys = keys.filter((k) => FIELD_META[k].kind === "bool");
	const numericKeys = keys.filter(
		(k) => FIELD_META[k].kind === "float" || FIELD_META[k].kind === "int",
	);
	const patternKeys = keys.filter(
		(k) => FIELD_META[k].kind === "regex" || FIELD_META[k].kind === "text",
	);

	return (
		<div>
			<h2 className="mb-3 font-display text-base font-semibold tracking-tight text-[var(--fg)]">
				Alert thresholds
			</h2>
			<p className="mt-1 text-xs text-[var(--ink-subtle)]">
				Leave all blank to alert on any change.
			</p>
			{boolKeys.length > 0 ? (
				<div className="mt-3 space-y-2">
					{boolKeys.map((key) => {
						const meta = FIELD_META[key];
						const checked = Boolean(value?.[key]);
						return (
							<label
								key={key}
								htmlFor={`threshold-${key}`}
								className="flex cursor-pointer items-start gap-2.5 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2 text-sm text-[var(--fg)]"
							>
								<input
									id={`threshold-${key}`}
									name={`threshold_${key}`}
									type="checkbox"
									checked={checked}
									onChange={(e) => setBool(key, e.target.checked)}
									className="mt-0.5 h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
								/>
								<span>
									<span className="font-medium">{resolveMetaText(meta.label, mode)}</span>
									<span className="block text-xs text-[var(--ink-subtle)]">
										{helpFor(meta, mode)}
									</span>
								</span>
							</label>
						);
					})}
				</div>
			) : null}
			<div className="mt-3 grid gap-4 sm:grid-cols-2">
				{numericKeys.map((key) => {
					const meta = FIELD_META[key];
					const error = numericError(key, meta.kind === "int");
					return (
						<div key={key}>
							<Label htmlFor={`threshold-${key}`}>{resolveMetaText(meta.label, mode)}</Label>
							<Input
								id={`threshold-${key}`}
								name={`threshold_${key}`}
								type="number"
								inputMode={meta.kind === "int" ? "numeric" : "decimal"}
								autoComplete="off"
								value={drafts[key]}
								min={meta.min}
								step={meta.step}
								placeholder={resolveMetaText(meta.placeholder, mode)}
								aria-invalid={error ? true : undefined}
								aria-describedby={`threshold-${key}-msg`}
								onChange={(e) =>
									setNumeric(key, e.target.value, meta.kind === "int")
								}
							/>
							<p
								id={`threshold-${key}-msg`}
								aria-live="polite"
								className={
									error
										? "mt-1 text-xs text-rose-600 dark:text-rose-400"
										: "mt-1 text-xs text-[var(--ink-subtle)]"
								}
							>
								{error ?? helpFor(meta, mode)}
							</p>
						</div>
					);
				})}
			</div>
			<div className="mt-4 space-y-4">
				{patternKeys.map((key) => {
					const meta = FIELD_META[key];
					const error = patternError(key);
					return (
						<div key={key}>
							<Label htmlFor={`threshold-${key}`}>{resolveMetaText(meta.label, mode)}</Label>
							<Input
								id={`threshold-${key}`}
								name={`threshold_${key}`}
								type="text"
								maxLength={256}
								autoComplete="off"
								spellCheck={false}
								value={drafts[key]}
								placeholder={resolveMetaText(meta.placeholder, mode)}
								aria-invalid={error ? true : undefined}
								aria-describedby={`threshold-${key}-msg`}
								onChange={(e) =>
									setPattern(key, e.target.value, meta.kind === "regex")
								}
							/>
							<p
								id={`threshold-${key}-msg`}
								aria-live="polite"
								className={
									error
										? "mt-1 text-xs text-rose-600 dark:text-rose-400"
										: "mt-1 text-xs text-[var(--ink-subtle)]"
								}
							>
								{error ?? helpFor(meta, mode)}
							</p>
						</div>
					);
				})}
			</div>
		</div>
	);
}
