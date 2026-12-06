"use client";

import { Input, Label, Textarea } from "@/components/ui";
import {
	applyIgnorePreset,
	IGNORE_PRESETS,
	MAX_TAGS,
	MAX_TIMEOUT_SEC,
	MIN_TIMEOUT_SEC,
	timeoutError,
} from "@/lib/monitor-form";
import type { MonitorMode } from "@/lib/types";

export function IgnoreRulesFields({
	idPrefix = "",
	ignoreSelectors,
	onIgnoreSelectorsChange,
	ignoreRegexes,
	onIgnoreRegexesChange,
}: {
	idPrefix?: string;
	ignoreSelectors: string;
	onIgnoreSelectorsChange: (value: string) => void;
	ignoreRegexes: string;
	onIgnoreRegexesChange: (value: string) => void;
}) {
	const ignoreId = `${idPrefix}ignore`;
	const regexId = `${idPrefix}ignoreRegex`;

	return (
		<>
			<div>
				<Label htmlFor={ignoreId}>
					Ignore CSS selectors (one per line, optional)
				</Label>
				<div className="mb-2 flex flex-wrap gap-2">
					{Object.entries(IGNORE_PRESETS).map(([key, sels]) => (
						<button
							key={key}
							type="button"
							className="rounded-md border border-[var(--hairline)] px-2 py-1 text-xs capitalize text-[var(--ink-muted)] hover:bg-[var(--surface-2)] hover:text-[var(--ink)]"
							onClick={() =>
								onIgnoreSelectorsChange(applyIgnorePreset(ignoreSelectors, sels))
							}
						>
							+ {key}
						</button>
					))}
				</div>
				<Textarea
					id={ignoreId}
					name="ignore_selectors"
					autoComplete="off"
					rows={3}
					value={ignoreSelectors}
					onChange={(e) => onIgnoreSelectorsChange(e.target.value)}
					placeholder={".cookie-banner\n#ads…"}
				/>
			</div>
			<div className="mt-3">
				<Label htmlFor={regexId}>
					Ignore text by regex (one per line, optional)
				</Label>
				<Textarea
					id={regexId}
					name="ignore_regexes"
					autoComplete="off"
					rows={3}
					value={ignoreRegexes}
					onChange={(e) => onIgnoreRegexesChange(e.target.value)}
					placeholder={"Price updated .* ago\nLast (login|visited): .*…"}
				/>
				<p className="mt-1 text-xs text-[var(--ink-subtle)]">
					Matched text is stripped before diffing — useful for timestamps or volatile
					counters.
				</p>
			</div>
		</>
	);
}

export function ScreenshotsToggleField({
	mode,
	checked,
	onChange,
}: {
	mode: MonitorMode;
	checked: boolean;
	onChange: (next: boolean) => void;
}) {
	const isVisual = mode === "visual";
	return (
		<label className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] px-3 py-2.5 text-sm text-[var(--ink)] transition hover:border-[var(--hairline-strong)]">
			<input
				type="checkbox"
				checked={isVisual ? true : checked}
				disabled={isVisual}
				onChange={(e) => onChange(e.target.checked)}
				className="h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]"
			/>
			<span>
				<span>Capture screenshots on changes</span>
				<span className="block text-xs text-[var(--ink-subtle)]">
					{isVisual
						? "Always enabled for visual diff monitors."
						: "Captures a visual snapshot on detected changes for side-by-side comparison."}
				</span>
			</span>
		</label>
	);
}

export function TagsField({
	id = "tags",
	value,
	onChange,
}: {
	id?: string;
	value: string;
	onChange: (next: string) => void;
}) {
	return (
		<div>
			<Label htmlFor={id}>Tags (optional)</Label>
			<Input
				id={id}
				name="tags"
				autoComplete="off"
				value={value}
				onChange={(e) => onChange(e.target.value)}
				placeholder="e.g. pricing, competitor, tier-1…"
			/>
			<p className="mt-1 text-xs text-[var(--ink-subtle)]">
				Comma-separated, up to {MAX_TAGS} tags (lowercased automatically).
			</p>
		</div>
	);
}

export function TimeoutSecondsField({
	id = "timeoutSeconds",
	value,
	onChange,
	allowEmpty = false,
}: {
	id?: string;
	value: string;
	onChange: (next: string) => void;
	allowEmpty?: boolean;
}) {
	const problem = value.trim() !== "" ? timeoutError(value, { allowEmpty }) : null;
	return (
		<div>
			<Label htmlFor={id}>
				Request timeout (seconds, {MIN_TIMEOUT_SEC}–{MAX_TIMEOUT_SEC})
			</Label>
			<Input
				id={id}
				name="timeout_seconds"
				type="number"
				inputMode="numeric"
				autoComplete="off"
				min={MIN_TIMEOUT_SEC}
				max={MAX_TIMEOUT_SEC}
				required={!allowEmpty}
				aria-invalid={problem ? true : undefined}
				value={value}
				onChange={(e) => onChange(e.target.value)}
				placeholder={allowEmpty ? "Leave blank to keep current (default 30s)…" : "30"}
			/>
			{problem ? (
				<p aria-live="polite" className="mt-1 text-xs text-[var(--warning)]">{problem}</p>
			) : (
				<p className="mt-1 text-xs text-[var(--ink-subtle)]">
					How long each check waits for the target page to respond ({MIN_TIMEOUT_SEC}–
					{MAX_TIMEOUT_SEC}s).
				</p>
			)}
		</div>
	);
}
