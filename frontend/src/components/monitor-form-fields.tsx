"use client";

import { Input, Label, Select, Textarea } from "@/components/ui";
import {
	applyIgnorePreset,
	IGNORE_PRESETS,
	MAX_TAGS,
	MAX_TIMEOUT_SEC,
	MIN_TIMEOUT_SEC,
	parseHeadersInput,
	timeoutError,
} from "@/lib/monitor-form";
import type { MonitorMode } from "@/lib/types";

export function IgnoreRulesFields({
	idPrefix = "",
	ignoreSelectors,
	onIgnoreSelectorsChange,
	ignoreRegexes,
	onIgnoreRegexesChange,
	showRegexes = true,
}: {
	idPrefix?: string;
	ignoreSelectors: string;
	onIgnoreSelectorsChange: (value: string) => void;
	ignoreRegexes: string;
	onIgnoreRegexesChange: (value: string) => void;
	showRegexes?: boolean;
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
					placeholder={".cookie-banner\n#ads"}
				/>
			</div>
			{showRegexes ? (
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
						placeholder={"Price updated .* ago\nLast (login|visited): .*"}
					/>
					<p className="mt-1 text-xs text-[var(--ink-subtle)]">
						Matched text is stripped before diffing — useful for timestamps or volatile
						counters.
					</p>
				</div>
			) : null}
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
				placeholder="e.g. pricing, competitor, tier-1"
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
				placeholder={allowEmpty ? "Leave blank to keep current (default 30s)" : "30"}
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

export function WaitSelectorField({
	id = "waitSelector",
	value,
	onChange,
}: {
	id?: string;
	value: string;
	onChange: (next: string) => void;
}) {
	return (
		<div>
			<Label htmlFor={id}>Wait for selector (optional)</Label>
			<Input
				id={id}
				name="wait_selector"
				autoComplete="off"
				spellCheck={false}
				value={value}
				onChange={(e) => onChange(e.target.value)}
				placeholder=".price-ready, [data-loaded='true']"
			/>
			<p className="mt-1 text-xs text-[var(--ink-subtle)]">
				CSS selector to wait for before extracting content or taking screenshots on slow SPAs.
			</p>
		</div>
	);
}

export function HttpRequestFields({
	idPrefix = "",
	httpMethod,
	onHttpMethodChange,
	headersRaw,
	onHeadersRawChange,
	configuredHeaderNames,
	clearStoredHeaders = false,
	onClearStoredHeadersChange,
	requestBody,
	onRequestBodyChange,
}: {
	idPrefix?: string;
	httpMethod: "GET" | "POST";
	onHttpMethodChange: (next: "GET" | "POST") => void;
	headersRaw: string;
	onHeadersRawChange: (next: string) => void;
	configuredHeaderNames?: string[] | null;
	clearStoredHeaders?: boolean;
	onClearStoredHeadersChange?: (clear: boolean) => void;
	requestBody: string;
	onRequestBodyChange: (next: string) => void;
}) {
	const headerProblem = headersRaw.trim() ? parseHeadersInput(headersRaw).error : null;
	const methodId = `${idPrefix}httpMethod`;
	const headersId = `${idPrefix}requestHeaders`;
	const bodyId = `${idPrefix}requestBody`;

	return (
		<div className="space-y-4 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] p-3.5">
			<div>
				<Label htmlFor={methodId}>HTTP method</Label>
				<Select
					id={methodId}
					name="http_method"
					value={httpMethod}
					onChange={(e) => onHttpMethodChange(e.target.value === "POST" ? "POST" : "GET")}
				>
					<option value="GET">GET (default)</option>
					<option value="POST">POST (GraphQL / JSON body)</option>
				</Select>
			</div>

			<div>
				<Label htmlFor={headersId}>Custom request headers (optional)</Label>
				{configuredHeaderNames && configuredHeaderNames.length > 0 ? (
					<div className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-[6px] border border-[var(--hairline)] bg-[var(--surface-1)] px-2.5 py-1.5 text-xs">
						<span className="text-[var(--ink-subtle)]">
							Stored headers: {configuredHeaderNames.join(", ")}
						</span>
						{onClearStoredHeadersChange ? (
							<label className="flex cursor-pointer items-center gap-1.5 text-[var(--fg)]">
								<input
									type="checkbox"
									checked={clearStoredHeaders}
									onChange={(e) => {
										const checked = e.target.checked;
										onClearStoredHeadersChange(checked);
										if (checked) onHeadersRawChange("");
									}}
								/>
								<span>Clear stored headers</span>
							</label>
						) : null}
					</div>
				) : null}
				<Textarea
					id={headersId}
					name="request_headers"
					rows={2}
					autoComplete="off"
					spellCheck={false}
					value={headersRaw}
					onChange={(e) => {
						const val = e.target.value;
						onHeadersRawChange(val);
						if (val && clearStoredHeaders && onClearStoredHeadersChange) {
							onClearStoredHeadersChange(false);
						}
					}}
					placeholder={"Authorization: Bearer your-token\nX-API-Key: your-key"}
					aria-invalid={headerProblem ? true : undefined}
				/>
				{headerProblem ? (
					<p aria-live="polite" className="mt-1 text-xs text-[var(--warning)]">
						{headerProblem}
					</p>
				) : (
					<p className="mt-1 text-xs text-[var(--ink-subtle)]">
						One <code>Header: Value</code> per line. Encrypted at rest; never sent to external hosts on redirect.
					</p>
				)}
			</div>

			{httpMethod === "POST" ? (
				<div>
					<Label htmlFor={bodyId}>Request body (POST)</Label>
					<Textarea
						id={bodyId}
						name="request_body"
						rows={3}
						autoComplete="off"
						spellCheck={false}
						value={requestBody}
						onChange={(e) => onRequestBodyChange(e.target.value)}
						placeholder={'{"query": "{ status { state } }"}'}
					/>
					<p className="mt-1 text-xs text-[var(--ink-subtle)]">
						Sent as the POST payload. Defaults to Content-Type: application/json when not overridden.
					</p>
				</div>
			) : null}
		</div>
	);
}
