"use client";

import { BrandLogo } from "@/components/brand-logo";
import { Input, Label, Select, Textarea } from "@/components/ui";
import { normalizeBrandLookupUrl, sanitizeExternalBrandUrl } from "@/lib/brand";
import {
	isReadmeMode,
	MONITOR_MODE_OPTIONS,
	needsJs,
	requiresSelector,
	selectorHelp,
	selectorLabel,
	selectorPlaceholder,
	showsSelector,
	supportsElementPicker,
} from "@/lib/modes";
import {
	applyIgnorePreset,
	IGNORE_PRESETS,
	intervalError,
	MAX_INTERVAL_MIN,
	MAX_TAGS,
	MAX_TIMEOUT_SEC,
	MIN_TIMEOUT_SEC,
	parseHeadersInput,
	parseInterval,
	timeoutError,
} from "@/lib/monitor-form";
import type { BrandInfo, MonitorMode } from "@/lib/types";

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

const MODE_HTTP_NOTICES: Partial<Record<MonitorMode, string>> = {
	readme:
		"README mode fetches README.md from the repo's default branch over HTTP.",
	site_links:
		"Site links mode reads the sitemap over HTTP and watches for added or removed URLs.",
	security_scan:
		"Security scan uses Cloudflare URL Scanner. It requires the server token; run daily or less often.",
	html_meta:
		"HTML / meta mode reads the raw HTML over HTTP and watches code-level facts. JavaScript is not needed.",
	rss_feed:
		"RSS mode reads the feed over HTTP and watches for added or removed entries.",
};

export function MonitorNameField({
	value,
	onChange,
	placeholder,
}: {
	value: string;
	onChange: (next: string) => void;
	placeholder?: string;
}) {
	return (
		<div>
			<Label htmlFor="name">Name</Label>
			<Input
				id="name"
				name="name"
				autoComplete="off"
				required
				value={value}
				onChange={(e) => onChange(e.target.value)}
				placeholder={placeholder}
			/>
		</div>
	);
}

export function MonitorUrlField({
	url,
	onChange,
	onBlur,
	mode,
	brandLoading,
	placeholder,
}: {
	url: string;
	onChange: (next: string) => void;
	onBlur: () => void;
	mode: MonitorMode;
	brandLoading: boolean;
	placeholder?: string;
}) {
	return (
		<div>
			<div className="flex items-center justify-between">
				<Label htmlFor="url">URL</Label>
				{brandLoading ? (
					<span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-[var(--primary)]">
						<svg
							className="size-3 animate-spin motion-reduce:animate-none"
							viewBox="0 0 24 24"
							fill="none"
							stroke="currentColor"
							strokeWidth="2"
							aria-hidden="true"
						>
							<circle cx="12" cy="12" r="10" strokeOpacity="0.25" />
							<path d="M12 2a10 10 0 0 1 10 10" />
						</svg>
						Discovering brand…
					</span>
				) : null}
			</div>
			<Input
				id="url"
				name="url"
				autoComplete="off"
				spellCheck={false}
				required
				type="text"
				value={url}
				onBlur={onBlur}
				onChange={(e) => onChange(e.target.value)}
				placeholder={
					isReadmeMode(mode)
						? "owner/repo or https://github.com/owner/repo"
						: placeholder
				}
			/>
			{isReadmeMode(mode) ? (
				<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
					Tracks the repository&apos;s <code>README.md</code> — any doc change on the
					default branch triggers a diff &amp; alert.
				</p>
			) : null}
		</div>
	);
}

export function MonitorBrandPreview({
	brand,
	brandHeroIdx,
	onHeroError,
	url,
	mode,
	fallbackName,
	brandLoading = false,
	variant = "create",
}: {
	brand: BrandInfo | null;
	brandHeroIdx: number;
	onHeroError: () => void;
	url: string;
	mode: MonitorMode;
	fallbackName: string;
	brandLoading?: boolean;
	variant?: "create" | "edit";
}) {
	if (variant === "create" && brandLoading) {
		return (
			<div className="flex items-center gap-2.5 rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3.5 py-2.5 text-xs text-[var(--ink-subtle)]">
				<svg
					className="size-3.5 animate-spin motion-reduce:animate-none"
					viewBox="0 0 24 24"
					fill="none"
					stroke="currentColor"
					strokeWidth="2"
					aria-hidden="true"
				>
					<circle cx="12" cy="12" r="10" strokeOpacity="0.25" />
					<path d="M12 2a10 10 0 0 1 10 10" />
				</svg>
				<span>Detecting website title, logo, and metadata…</span>
			</div>
		);
	}
	if (!brand) return null;

	const lookupTarget = normalizeBrandLookupUrl(url, mode) || url;
	const rawHeroCandidates = brand.hero_candidates?.length
		? brand.hero_candidates
		: brand.hero_url
			? [brand.hero_url]
			: [];
	const heroCandidates = rawHeroCandidates
		.map((u) => sanitizeExternalBrandUrl(u))
		.filter((u): u is string => Boolean(u));
	const logoCandidates = brand.logo_candidates
		?.map((u) => sanitizeExternalBrandUrl(u))
		.filter((u): u is string => Boolean(u));
	const heroSrc = brandHeroIdx < heroCandidates.length ? heroCandidates[brandHeroIdx]! : null;

	if (variant === "edit") {
		return (
			<div className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] p-3.5">
				<div className="flex items-start gap-3">
					<BrandLogo
						brand={{ logo_url: brand.logo_url }}
						extraFallbacks={logoCandidates}
						name={brand.title || fallbackName}
						domain={lookupTarget}
						size={36}
					/>
					<div className="min-w-0 flex-1">
						{brand.title ? (
							<p className="truncate text-sm font-medium text-[var(--fg)]">
								{brand.title}
							</p>
						) : null}
						{brand.description ? (
							<p className="mt-0.5 line-clamp-2 text-xs text-[var(--ink-muted)]">
								{brand.description}
							</p>
						) : (
							<p className="text-xs text-[var(--ink-subtle)]">
								No brand description detected.
							</p>
						)}
					</div>
				</div>
				{heroSrc ? (
					<div className="mt-3 overflow-hidden rounded-md border border-[var(--hairline)]">
						<img
							src={heroSrc}
							alt="Website thumbnail preview"
							width={800}
							height={240}
							referrerPolicy="no-referrer"
							onError={onHeroError}
							className="max-h-48 w-full object-cover object-top"
						/>
					</div>
				) : null}
			</div>
		);
	}

	const previewHost = (() => {
		try {
			return new URL(lookupTarget).hostname.replace(/^www\./, "");
		} catch {
			return "";
		}
	})();

	return (
		<div className="overflow-hidden rounded-[12px] border border-[var(--hairline)] bg-[var(--surface-1)]">
			{heroSrc ? (
				<div className="relative h-24 w-full overflow-hidden bg-[var(--surface-2)]">
					<img
						src={heroSrc}
						alt=""
						width={800}
						height={240}
						referrerPolicy="no-referrer"
						className="size-full object-cover object-top"
						onError={onHeroError}
					/>
					<div className="absolute inset-0 bg-[#010102]/20" />
				</div>
			) : (
				<div className="relative flex h-16 w-full items-center justify-between bg-[linear-gradient(135deg,#0f172a,#1d4ed8)] px-4 text-white">
					<div className="min-w-0">
						<p className="truncate text-sm font-semibold">
							{brand.title || previewHost || "Website"}
						</p>
						{previewHost ? (
							<p className="truncate font-mono text-[11px] text-white/70">
								{previewHost}
							</p>
						) : null}
					</div>
					{mode !== "json_field" ? (
						<span className="shrink-0 rounded-full border border-white/20 bg-black/30 px-2 py-0.5 text-[10px] text-white/85">
							Web preview on create
						</span>
					) : null}
				</div>
			)}
			<div className="flex items-start gap-3 p-3.5">
				<BrandLogo
					brand={{ logo_url: brand.logo_url }}
					extraFallbacks={logoCandidates}
					name={brand.title || fallbackName || previewHost || "Site"}
					domain={lookupTarget}
					size={40}
				/>
				<div className="min-w-0 flex-1">
					<div className="flex items-center gap-2">
						<p className="truncate text-sm font-semibold text-[var(--fg)]">
							{brand.title || previewHost || "Discovered Brand"}
						</p>
						<span className="rounded-full bg-[var(--semantic-success)]/10 px-2 py-0.5 text-[10px] font-semibold text-[var(--semantic-success)]">
							Brand Preview
						</span>
					</div>
					{brand.description ? (
						<p className="mt-0.5 line-clamp-2 text-xs text-[var(--ink-muted)] leading-relaxed">
							{brand.description}
						</p>
					) : brand.title ? (
						<p className="mt-0.5 text-xs text-[var(--ink-subtle)]">
							Title and site icon detected.
						</p>
					) : (
						<p className="mt-0.5 text-xs text-[var(--ink-subtle)]">
							Site icon preview (full preview captured on create).
						</p>
					)}
				</div>
			</div>
		</div>
	);
}

export function MonitorModeField({
	id = "mode",
	value,
	onChange,
	allowedModes,
	showHint = true,
}: {
	id?: string;
	value: MonitorMode;
	onChange: (next: MonitorMode) => void;
	allowedModes?: readonly MonitorMode[];
	showHint?: boolean;
}) {
	const options = allowedModes
		? MONITOR_MODE_OPTIONS.filter((o) => allowedModes.includes(o.value))
		: MONITOR_MODE_OPTIONS;
	return (
		<div>
			<Label htmlFor={id}>Mode</Label>
			<Select
				id={id}
				value={value}
				onChange={(e) => onChange(e.target.value as MonitorMode)}
			>
				{options.map((o) => (
					<option key={o.value} value={o.value}>
						{o.optionLabel}
					</option>
				))}
			</Select>
			{showHint ? (
				<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
					{MONITOR_MODE_OPTIONS.find((o) => o.value === value)?.hint}
				</p>
			) : null}
		</div>
	);
}

export function MonitorIntervalField({
	id = "interval",
	value,
	onChange,
	minInterval,
}: {
	id?: string;
	value: string;
	onChange: (next: string) => void;
	minInterval: number;
}) {
	const problem = intervalError(parseInterval(value), minInterval);
	return (
		<div>
			<Label htmlFor={id}>
				Check interval (minutes, {minInterval}–{MAX_INTERVAL_MIN})
			</Label>
			<Input
				id={id}
				type="number"
				min={minInterval}
				max={MAX_INTERVAL_MIN}
				required
				value={value}
				onChange={(e) => onChange(e.target.value)}
			/>
			{problem && value.trim() !== "" ? (
				<p className="mt-1 text-xs text-[var(--warning)]">{problem}</p>
			) : null}
		</div>
	);
}

export function MonitorJsOrNoticeField({
	mode,
	jsRequired,
	onJsRequiredChange,
	title,
	description,
	omitSecurityScanNotice = false,
}: {
	mode: MonitorMode;
	jsRequired: boolean;
	onJsRequiredChange: (next: boolean) => void;
	title: string;
	description?: string;
	omitSecurityScanNotice?: boolean;
}) {
	if (needsJs(mode)) {
		return (
			<label className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] px-3 py-2.5 text-sm text-[var(--ink)] transition hover:border-[var(--hairline-strong)]">
				<input
					type="checkbox"
					checked={mode === "visual" ? true : jsRequired}
					disabled={mode === "visual"}
					onChange={(e) => onJsRequiredChange(e.target.checked)}
					className="h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
				/>
				{description ? (
					<span>
						<span>{title}</span>
						<span className="block text-xs text-[var(--ink-subtle)]">
							{description}
						</span>
					</span>
				) : (
					title
				)}
				{mode === "visual" ? (
					<span className="text-xs text-[var(--ink-subtle)]">
						— always on for visual diff
					</span>
				) : null}
			</label>
		);
	}
	if (omitSecurityScanNotice && mode === "security_scan") return null;
	const notice = MODE_HTTP_NOTICES[mode];
	return notice ? (
		<p className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2 text-xs text-[var(--ink-subtle)]">
			{notice}
		</p>
	) : null;
}

export function MonitorSelectorField({
	id = "listSelector",
	mode,
	value,
	onChange,
	onOpenPicker,
}: {
	id?: string;
	mode: MonitorMode;
	value: string | null;
	onChange: (next: string | null) => void;
	onOpenPicker?: () => void;
}) {
	if (!showsSelector(mode)) return null;
	return (
		<div>
			<Label htmlFor={id}>{selectorLabel(mode)}</Label>
			<Input
				id={id}
				name="css_selector"
				autoComplete="off"
				spellCheck={false}
				required={requiresSelector(mode)}
				value={value ?? ""}
				onChange={(e) => onChange(e.target.value || null)}
				placeholder={selectorPlaceholder(mode)}
			/>
			{onOpenPicker && supportsElementPicker(mode) ? (
				<button
					type="button"
					onClick={onOpenPicker}
					className="mt-1.5 text-xs font-medium text-[var(--primary)] underline-offset-2 hover:underline"
				>
					Pick element visually instead
				</button>
			) : null}
			<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
				{selectorHelp(mode)}
			</p>
		</div>
	);
}

export function MonitorIntentFields({
	watchNote,
	onWatchNoteChange,
	semanticTrigger,
	onSemanticTriggerChange,
}: {
	watchNote: string;
	onWatchNoteChange: (next: string) => void;
	semanticTrigger: string;
	onSemanticTriggerChange: (next: string) => void;
}) {
	return (
		<>
			<div>
				<Label htmlFor="watch">Watch note (optional)</Label>
				<Input
					id="watch"
					name="watch_note"
					autoComplete="off"
					value={watchNote}
					onChange={(e) => onWatchNoteChange(e.target.value)}
					placeholder="e.g. Only care about pricing plan changes"
				/>
				<p className="mt-1 text-xs text-[var(--ink-subtle)]">
					Focuses AI summaries and helps you remember intent.
				</p>
			</div>
			<div>
				<Label htmlFor="semanticTrigger">Semantic alert condition (optional)</Label>
				<Input
					id="semanticTrigger"
					name="semantic_trigger"
					autoComplete="off"
					value={semanticTrigger}
					onChange={(e) => onSemanticTriggerChange(e.target.value)}
					placeholder="e.g. Alert only if pricing increases or a new tier is added"
				/>
				<p className="mt-1 text-xs text-[var(--ink-subtle)]">
					Requires a configured LLM. Non-matching changes are filtered out; if AI
					evaluation is unavailable or fails, the change is allowed through (fail-open).
				</p>
			</div>
		</>
	);
}
