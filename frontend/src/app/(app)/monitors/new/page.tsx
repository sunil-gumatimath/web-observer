"use client";

import dynamic from "next/dynamic";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
	Button,
	Card,
	ErrorBox,
	Input,
	Label,
	PageHeader,
	SegmentedControl,
	Select,
} from "@/components/ui";
import { ThresholdEditor } from "@/components/threshold-editor";
import {
	HttpRequestFields,
	IgnoreRulesFields,
	ScreenshotsToggleField,
	TagsField,
	TimeoutSecondsField,
	WaitSelectorField,
} from "@/components/monitor-form-fields";
import { BrandLogo } from "@/components/brand-logo";
import { api } from "@/lib/api";
import { normalizeBrandLookupUrl } from "@/lib/brand";
import type {
	BrandInfo,
	MonitorCreateInput,
	MonitorMode,
	SitemapDiscovery as SitemapDiscoveryResult,
	SitemapImportResult,
	Usage,
} from "@/lib/types";
import {
	isReadmeMode,
	MONITOR_MODE_OPTIONS,
	needsJs,
	requiresSelector,
	SITEMAP_IMPORT_MODES,
	selectorHelp,
	selectorLabel,
	selectorPlaceholder,
	showsIgnore,
	showsIgnoreRegexes,
	showsSelector,
	supportsElementPicker,
} from "@/lib/modes";
import {
	DEFAULT_MIN_INTERVAL_MIN,
	DEFAULT_TIMEOUT_SEC,
	intervalError,
	MAX_INTERVAL_MIN,
	normalizeUrl,
	parseHeadersInput,
	parseInterval,
	parseLinesInput,
	parseTagsInput,
	parseTimeout,
	timeoutError,
} from "@/lib/monitor-form";
import { ensureWorkspace } from "@/lib/workspace";
import { fetchCached, invalidateCachePrefix } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";

const SelectorPicker = dynamic(
	() => import("@/components/selector-picker").then((m) => m.SelectorPicker),
	{ ssr: false },
);

/** webdog.ai-parity starter templates — one-click monitor presets. */
const STARTER_TEMPLATES: Array<{
	label: string;
	name: string;
	mode: MonitorMode;
	interval: number;
}> = [
	{ label: "Pricing page", name: "Pricing", mode: "page_content", interval: 60 },
	{ label: "Product price", name: "Product price", mode: "product_price", interval: 1440 },
	{ label: "Changelog", name: "Changelog", mode: "rss_feed", interval: 1440 },
	{ label: "Job listings", name: "Jobs", mode: "list_items", interval: 60 },
	{ label: "API / JSON", name: "API status", mode: "json_field", interval: 60 },
	{ label: "Visual diff", name: "Visual diff", mode: "visual", interval: 1440 },
	{ label: "HTML / meta", name: "SEO & meta", mode: "html_meta", interval: 1440 },
	{ label: "Docs page", name: "Docs", mode: "page_content", interval: 1440 },
	{ label: "Site links", name: "Site links", mode: "site_links", interval: 1440 },
	{ label: "README", name: "README", mode: "readme", interval: 1440 },
];

export default function NewMonitorPage() {
	usePageTitle("New monitor");
	const router = useRouter();
	const [createMode, setCreateMode] = useState<"single" | "sitemap">("single");
	const [usage, setUsage] = useState<Usage | null>(null);
	const [name, setName] = useState("");
	const [url, setUrl] = useState("");
	const [mode, setMode] = useState<MonitorMode>("page_content");
	const [intervalRaw, setIntervalRaw] = useState("60");
	const [timeoutRaw, setTimeoutRaw] = useState(String(DEFAULT_TIMEOUT_SEC));
	const [email, setEmail] = useState("");
	const [jsRequired, setJsRequired] = useState(false);
	const [waitSelector, setWaitSelector] = useState("");
	const [httpMethod, setHttpMethod] = useState<"GET" | "POST">("GET");
	const [headersRaw, setHeadersRaw] = useState("");
	const [requestBody, setRequestBody] = useState("");
	const [screenshotsEnabled, setScreenshotsEnabled] = useState(false);
	const [tagsRaw, setTagsRaw] = useState("");
	const [watchNote, setWatchNote] = useState("");
	const [semanticTrigger, setSemanticTrigger] = useState("");
	const [ignoreSelectors, setIgnoreSelectors] = useState("");
	const [ignoreRegexes, setIgnoreRegexes] = useState("");
	const [cssSelector, setCssSelector] = useState<string | null>(null);
	const [pickerOpen, setPickerOpen] = useState(false);
	const [alertConfig, setAlertConfig] = useState<Record<string, unknown> | null>(null);
	const [runNow, setRunNow] = useState(true);
	const [brand, setBrand] = useState<BrandInfo | null>(null);
	const [brandLoading, setBrandLoading] = useState(false);
	const [brandHeroIdx, setBrandHeroIdx] = useState(0);
	const [error, setError] = useState<string | null>(null);
	const [saving, setSaving] = useState(false);
	const minInterval = usage?.min_check_interval_minutes ?? DEFAULT_MIN_INTERVAL_MIN;
	const nameRef = useRef(name);
	useEffect(() => {
		nameRef.current = name;
	}, [name]);
	const lookupSeqRef = useRef(0);
	const lookupAbortRef = useRef<AbortController | null>(null);

	useEffect(() => {
		let cancelled = false;
		(async () => {
			try {
				const ws = await ensureWorkspace();
				const u = await fetchCached(cacheKeys.usage(ws), () => api.getUsage(ws));
				if (!cancelled) setUsage(u);
			} catch {
				// Usage is advisory for the min interval hint; keep default fallback.
			}
		})();
		return () => {
			cancelled = true;
		};
	}, []);

	const lookupBrand = useCallback(async (rawUrl?: string) => {
		const candidate = normalizeBrandLookupUrl(rawUrl ?? url, mode);
		if (!candidate) return;
		const seq = ++lookupSeqRef.current;
		lookupAbortRef.current?.abort();
		const ac = new AbortController();
		lookupAbortRef.current = ac;
		setBrandLoading(true);
		try {
			const ws = await ensureWorkspace();
			const info = await api.brandInfo(ws, candidate, { signal: ac.signal });
			if (lookupSeqRef.current !== seq) return;
			setBrandHeroIdx(0);
			setBrand(info);
			if (info.title && !nameRef.current.trim()) setName(info.title);
		} catch (err) {
			if (ac.signal.aborted || lookupSeqRef.current !== seq) return;
			void err;
			setBrand(null);
		} finally {
			if (lookupSeqRef.current === seq) setBrandLoading(false);
		}
	}, [url, mode]);

	// Auto-lookup brand on typing with debounce (supports GitHub shorthands in readme mode)
	useEffect(() => {
		const candidate = normalizeBrandLookupUrl(url, mode);
		if (!candidate) {
			lookupSeqRef.current += 1;
			lookupAbortRef.current?.abort();
			const timer = setTimeout(() => {
				setBrand(null);
				setBrandLoading(false);
			}, 0);
			return () => clearTimeout(timer);
		}
		const timer = setTimeout(() => {
			void lookupBrand(candidate);
		}, 600);
		return () => {
			clearTimeout(timer);
			lookupAbortRef.current?.abort();
		};
	}, [url, lookupBrand, mode]);

	useEffect(() => {
		const isDirty = Boolean(name.trim() || url.trim() || cssSelector?.trim());
		if (!isDirty || saving) return;
		const onBeforeUnload = (e: BeforeUnloadEvent) => {
			e.preventDefault();
			e.returnValue = "";
		};
		window.addEventListener("beforeunload", onBeforeUnload);
		return () => window.removeEventListener("beforeunload", onBeforeUnload);
	}, [name, url, cssSelector, saving]);

	function applyModeSelection(nextMode: MonitorMode, intervalOverride?: number) {
		if (selectorLabel(nextMode) !== selectorLabel(mode)) {
			setCssSelector(null);
		}
		setMode(nextMode);
		if (intervalOverride !== undefined) {
			setIntervalRaw(String(Math.max(intervalOverride, minInterval)));
		} else if (nextMode === "security_scan") {
			setIntervalRaw(String(Math.max(1440, minInterval)));
		}
		if (nextMode === "visual") {
			setJsRequired(true);
			setScreenshotsEnabled(true);
		} else if (intervalOverride !== undefined) {
			setJsRequired(false);
		}
		if (!needsJs(nextMode)) {
			setJsRequired(false);
		}
	}

	async function onSubmit(e: FormEvent) {
		e.preventDefault();
		const interval = parseInterval(intervalRaw);
		const intervalProblem = intervalError(interval, minInterval);
		if (intervalProblem) {
			setError(intervalProblem);
			document.getElementById("interval")?.focus();
			return;
		}
		const timeoutProblem = timeoutError(timeoutRaw);
		if (timeoutProblem) {
			setError(timeoutProblem);
			document.getElementById("timeoutSeconds")?.focus();
			return;
		}
		const timeout = parseTimeout(timeoutRaw);
		const finalUrl = normalizeUrl(url, mode);
		if (!finalUrl) {
			setError("A valid URL is required.");
			document.getElementById("url")?.focus();
			return;
		}
		const needsPath = requiresSelector(mode);
		if (needsPath && !cssSelector?.trim()) {
			setError(
				mode === "list_items"
					? "List items mode requires a CSS selector."
					: "JSON field mode requires a JSON path.",
			);
			document.getElementById("listSelector")?.focus();
			return;
		}
		setSaving(true);
		setError(null);
		try {
			const parsedHeaders =
				mode === "json_field" ? parseHeadersInput(headersRaw) : { headers: null, error: null };
			if (parsedHeaders.error) {
				setError(parsedHeaders.error);
				setSaving(false);
				return;
			}
			const ws = await ensureWorkspace();
			const ignore = parseLinesInput(ignoreSelectors);
			const ignoreRegex = parseLinesInput(ignoreRegexes);
			const payload: MonitorCreateInput & { timeout_seconds?: number } = {
				name: name.trim() || brand?.title || finalUrl.replace(/^https?:\/\//, ""),
				url: finalUrl,
				mode,
				css_selector: cssSelector || null,
				schedule_interval_minutes: interval!,
				timeout_seconds: timeout!,
				notification_email: email || undefined,
				js_required: mode === "visual" ? true : needsJs(mode) ? jsRequired : false,
				wait_selector:
					mode === "visual" || (needsJs(mode) && jsRequired)
						? waitSelector.trim() || null
						: null,
				screenshots_enabled: mode === "visual" ? true : screenshotsEnabled,
				tags: parseTagsInput(tagsRaw),
				watch_note: watchNote.trim() || null,
				semantic_trigger: semanticTrigger.trim() || null,
				ignore_selectors: showsIgnore(mode) && ignore.length ? ignore : null,
				ignore_regexes: showsIgnoreRegexes(mode) && ignoreRegex.length ? ignoreRegex : null,
				...(alertConfig && Object.keys(alertConfig).length > 0
					? { alert_config: alertConfig }
					: {}),
				...(mode === "json_field" && httpMethod !== "GET" ? { http_method: httpMethod } : {}),
				...(mode === "json_field" && httpMethod === "POST" && requestBody.trim()
					? { request_body: requestBody }
					: {}),
				...(mode === "json_field" && parsedHeaders.headers
					? { request_headers: parsedHeaders.headers }
					: {}),
				run_now: runNow,
			};
			const monitor = await api.createMonitor(ws, payload);
			invalidateCachePrefix(cacheKeys.monitors(ws));
			invalidateCachePrefix(cacheKeys.usage(ws));
			// run_now is handled server-side in the same POST to avoid a second
			// round-trip (~0.7s saved). No second await here — navigate immediately.
			router.push(`/monitors/${monitor.id}?fresh=1`);
		} catch (err) {
			setError(err instanceof Error ? err.message : "Failed to create monitor");
			setSaving(false);
		}
	}

	return (
		<div className="monitor-create-page mx-auto w-full max-w-3xl">
			<PageHeader
				title="Create monitor"
				description="Watch page content, a site's sitemap links, or a product's price."
			/>
			{error ? <ErrorBox message={error} /> : null}

			<div className="mb-5 flex justify-center">
				<SegmentedControl
					ariaLabel="Create mode"
					value={createMode}
					onChange={setCreateMode}
					options={[
						{ value: "single", label: "Single URL" },
						{ value: "sitemap", label: "From sitemap" },
					]}
				/>
			</div>

			{createMode === "sitemap" ? (
				<SitemapDiscovery
					minInterval={minInterval}
					onDone={() => router.push("/monitors")}
					onCancel={() => setCreateMode("single")}
				/>
			) : (
				<Card className="mx-auto w-full max-w-3xl">
					<form onSubmit={onSubmit} className="space-y-5">
						<div>
							<Label htmlFor="name">Name</Label>
							<Input
								id="name"
								name="name"
								autoComplete="off"
								required
								value={name}
								onChange={(e) => setName(e.target.value)}
								placeholder="e.g. My monitor name"
							/>
						</div>
						<div>
							<div className="flex items-center justify-between">
								<Label htmlFor="url">URL</Label>
								{brandLoading ? (
									<span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-[var(--primary)]">
										<svg className="size-3 animate-spin motion-reduce:animate-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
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
								value={url}
								onBlur={() => lookupBrand()}
								onChange={(e) => setUrl(e.target.value)}
								placeholder={isReadmeMode(mode) ? "owner/repo or https://github.com/owner/repo" : "https://example.com/pricing or example.com"}
							/>
							{isReadmeMode(mode) ? (
								<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
									Tracks the repository&apos;s <code>README.md</code> — any doc change on the default branch triggers a diff &amp; alert.
								</p>
							) : null}
						</div>

						{brandLoading ? (
							<div className="flex items-center gap-2.5 rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3.5 py-2.5 text-xs text-[var(--ink-subtle)]">
								<svg className="size-3.5 animate-spin motion-reduce:animate-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
									<circle cx="12" cy="12" r="10" strokeOpacity="0.25" />
									<path d="M12 2a10 10 0 0 1 10 10" />
								</svg>
								<span>Detecting website title, logo, and metadata…</span>
							</div>
						) : brand ? (() => {
							const lookupTarget = normalizeBrandLookupUrl(url, mode) || url;
							const heroCandidates = brand.hero_candidates?.length
								? brand.hero_candidates
								: brand.hero_url
									? [brand.hero_url]
									: [];
							const heroSrc = brandHeroIdx < heroCandidates.length ? heroCandidates[brandHeroIdx]! : null;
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
												onError={() => setBrandHeroIdx((i) => i + 1)}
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
													<p className="truncate font-mono text-[11px] text-white/70">{previewHost}</p>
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
											extraFallbacks={brand.logo_candidates}
											name={brand.title || name || previewHost || "Site"}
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
												<p className="mt-0.5 text-xs text-[var(--ink-subtle)]">Title and site icon detected.</p>
											) : (
												<p className="mt-0.5 text-xs text-[var(--ink-subtle)]">Site icon preview (full preview captured on create).</p>
											)}
										</div>
									</div>
								</div>
							);
						})() : null}
						<details className="rounded-lg border border-[var(--hairline)] px-3">
							<summary className="cursor-pointer py-2 text-sm font-medium text-[var(--ink)] marker:text-[var(--ink-muted)]">
								Use a starter template
								<span className="ml-2 text-xs font-normal text-[var(--ink-subtle)]">
									Optional presets for mode and interval
								</span>
							</summary>
							<div className="space-y-2 pb-3">
							<div className="flex flex-wrap gap-2">
								{STARTER_TEMPLATES.map((t) => (
									<button
										key={t.label}
										type="button"
										className="rounded-lg border border-[var(--hairline)] px-2.5 py-1.5 text-xs font-medium capitalize text-[var(--ink-muted)] transition hover:border-[var(--hairline-strong)] hover:text-[var(--ink)] hover:bg-[var(--surface-2)]"
										onClick={() => {
											if (!name.trim()) setName(t.name);
											applyModeSelection(t.mode, t.interval);
										}}
									>
										{t.label}
									</button>
								))}
							</div>
							</div>
						</details>
						<div>
							<Label htmlFor="mode">Mode</Label>
							<Select
								id="mode"
								value={mode}
								onChange={(e) => {
									applyModeSelection(e.target.value as MonitorMode);
								}}
							>
								{MONITOR_MODE_OPTIONS.map((o) => (
									<option key={o.value} value={o.value}>
										{o.optionLabel}
									</option>
								))}
							</Select>
							<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
								{MONITOR_MODE_OPTIONS.find((o) => o.value === mode)?.hint}
							</p>
						</div>
						<div>
							<Label htmlFor="interval">
								Check interval (minutes, {minInterval}–{MAX_INTERVAL_MIN})
							</Label>
							<Input
								id="interval"
								type="number"
								min={minInterval}
								max={MAX_INTERVAL_MIN}
								required
								value={intervalRaw}
								onChange={(e) => setIntervalRaw(e.target.value)}
							/>
							{intervalError(parseInterval(intervalRaw), minInterval) &&
							intervalRaw.trim() !== "" ? (
								<p className="mt-1 text-xs text-[var(--warning)]">
									{intervalError(parseInterval(intervalRaw), minInterval)}
								</p>
							) : null}
						</div>
						<div>
							<Label htmlFor="email">Alert email (optional)</Label>
							<Input
								id="email"
								name="email"
								type="email"
								spellCheck={false}
								value={email}
								onChange={(e) => setEmail(e.target.value)}
								placeholder="you@company.com"
							/>
						</div>
						{needsJs(mode) ? (
							<label className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] px-3 py-2.5 text-sm text-[var(--ink)] transition hover:border-[var(--hairline-strong)]">
								<input
									type="checkbox"
									checked={mode === "visual" ? true : jsRequired}
									disabled={mode === "visual"}
									onChange={(e) => setJsRequired(e.target.checked)}
									className="h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
								/>
								<span>
									<span>Load page with JavaScript</span>
									<span className="block text-xs text-[var(--ink-subtle)]">
										Use for sites that need JavaScript to show their content.
									</span>
								</span>
								{mode === "visual" ? (
									<span className="text-xs text-[var(--ink-subtle)]">
										— always on for visual diff
									</span>
								) : null}
							</label>
						) : mode === "readme" ? (
							<p className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2 text-xs text-[var(--ink-subtle)]">
								README mode fetches <code>README.md</code> from the repo&apos;s default branch over HTTP.
							</p>
						) : mode === "site_links" ? (
							<p className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2 text-xs text-[var(--ink-subtle)]">
								Site links mode reads the sitemap over HTTP and watches for
								added or removed URLs.
							</p>
						) : mode === "security_scan" ? null : mode === "html_meta" ? (
						<p className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2 text-xs text-[var(--ink-subtle)]">
							HTML / meta mode reads the raw HTML over HTTP and watches
							code-level facts. JavaScript is not needed.
						</p>
						) : (
						<p className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2 text-xs text-[var(--ink-subtle)]">
							RSS mode reads the feed over HTTP and watches for added or removed entries.
						</p>
						)}
						<ScreenshotsToggleField
							mode={mode}
							checked={screenshotsEnabled}
							onChange={setScreenshotsEnabled}
						/>
						<TagsField value={tagsRaw} onChange={setTagsRaw} />
						{showsSelector(mode) ? (
							<div>
								<Label htmlFor="listSelector">{selectorLabel(mode)}</Label>
								<Input
									id="listSelector"
									name="css_selector"
									autoComplete="off"
									spellCheck={false}
									required={requiresSelector(mode)}
									value={cssSelector ?? ""}
									onChange={(e) => setCssSelector(e.target.value || null)}
									placeholder={selectorPlaceholder(mode)}
								/>
								{supportsElementPicker(mode) ? (
									<button
										type="button"
										onClick={() => setPickerOpen(true)}
										className="mt-1.5 text-xs font-medium text-[var(--primary)] underline-offset-2 hover:underline"
									>
										Pick element visually instead
									</button>
								) : null}
								<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
									{selectorHelp(mode)}
								</p>
							</div>
						) : null}
						<details className="rounded-lg border border-[var(--hairline)] px-3.5">
							<summary className="cursor-pointer py-3 text-sm font-medium text-[var(--ink)] marker:text-[var(--ink-muted)]">
								Advanced options
								<span className="ml-2 text-xs font-normal text-[var(--ink-subtle)]">
									Alert filters and ignored content
								</span>
							</summary>
							<div className="space-y-5 pb-4">
								<div>
									<Label htmlFor="watch">Watch note (optional)</Label>
									<Input
										id="watch"
										name="watch_note"
										autoComplete="off"
										value={watchNote}
										onChange={(e) => setWatchNote(e.target.value)}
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
										onChange={(e) => setSemanticTrigger(e.target.value)}
										placeholder="e.g. Alert only if pricing increases or a new tier is added"
									/>
									<p className="mt-1 text-xs text-[var(--ink-subtle)]">
										Requires a configured LLM. Non-matching changes are filtered out; if AI evaluation is unavailable or fails, the change is allowed through (fail-open).
									</p>
								</div>
								<TimeoutSecondsField value={timeoutRaw} onChange={setTimeoutRaw} />
								{mode === "visual" || (needsJs(mode) && jsRequired) ? (
									<WaitSelectorField value={waitSelector} onChange={setWaitSelector} />
								) : null}
								{mode === "json_field" ? (
									<HttpRequestFields
										httpMethod={httpMethod}
										onHttpMethodChange={setHttpMethod}
										headersRaw={headersRaw}
										onHeadersRawChange={setHeadersRaw}
										requestBody={requestBody}
										onRequestBodyChange={setRequestBody}
									/>
								) : null}
								<ThresholdEditor mode={mode} value={alertConfig} onChange={setAlertConfig} />
								{showsIgnore(mode) ? (
									<IgnoreRulesFields
										ignoreSelectors={ignoreSelectors}
										onIgnoreSelectorsChange={setIgnoreSelectors}
										ignoreRegexes={ignoreRegexes}
										onIgnoreRegexesChange={setIgnoreRegexes}
										showRegexes={showsIgnoreRegexes(mode)}
									/>
								) : null}
							</div>
						</details>
						<label className="flex items-center gap-2 text-sm text-[var(--ink-muted)]">
							<input
								type="checkbox"
								checked={runNow}
								onChange={(e) => setRunNow(e.target.checked)}
								className="h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
							/>
							Run first check immediately (see result, then keep or delete)
						</label>
						<div className="flex gap-2 border-t border-[var(--hairline)] pt-5">
							<Button type="submit" disabled={saving}>
								{saving ? "Creating…" : "Create monitor"}
							</Button>
							<Button
								type="button"
								variant="ghost"
								onClick={() => router.push("/monitors")}
							>
								Cancel
							</Button>
						</div>
					</form>
					{pickerOpen ? (
						<SelectorPicker
							open={pickerOpen}
							initialUrl={normalizeUrl(url, mode)}
							mode={mode}
							initialJsRequired={mode === "visual" ? true : jsRequired}
							onClose={() => setPickerOpen(false)}
							onPick={(sel) => {
								setCssSelector(sel);
								setPickerOpen(false);
							}}
						/>
					) : null}
				</Card>
			)}
		</div>
	);
}

/**
 * Sitemap-driven bulk monitor creation.
 * 1. Enter a site URL → discover its sitemap URLs.
 * 2. Select which pages to monitor (checklist).
 * 3. Configure shared options, then create all selected monitors at once.
 */
function SitemapDiscovery({
	minInterval,
	onDone,
	onCancel,
}: {
	minInterval: number;
	onDone: () => void;
	onCancel: () => void;
}) {
	const [siteUrl, setSiteUrl] = useState("");
	const [discovery, setDiscovery] = useState<SitemapDiscoveryResult | null>(
		null,
	);
	const [selected, setSelected] = useState<Set<string>>(new Set());
	const [mode, setMode] = useState<MonitorMode>("site_links");
	const [intervalRaw, setIntervalRaw] = useState("60");
	const [jsRequired, setJsRequired] = useState(false);
	const [ignoreSelectors, setIgnoreSelectors] = useState("");
	const [ignoreRegexes, setIgnoreRegexes] = useState("");
	const [cssSelector, setCssSelector] = useState<string | null>(null);
	const [discovering, setDiscovering] = useState(false);
	const [creating, setCreating] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const [result, setResult] = useState<SitemapImportResult | null>(null);
	const [submittedUrls, setSubmittedUrls] = useState<string[]>([]);

	function toggleAll(next: boolean) {
		if (!discovery) return;
		setSelected(next ? new Set(discovery.urls) : new Set());
	}

	function toggleOne(url: string) {
		setSelected((prev) => {
			const next = new Set(prev);
			if (next.has(url)) next.delete(url);
			else next.add(url);
			return next;
		});
	}

	async function onDiscover() {
		setDiscovering(true);
		setError(null);
		setDiscovery(null);
		setSelected(new Set());
		try {
			const ws = await ensureWorkspace();
			const res = await api.discoverSitemap(ws, siteUrl);
			setDiscovery(res);
			setSelected(new Set(res.urls));
		} catch (e) {
			const msg = e instanceof Error ? e.message : "Sitemap discovery failed";
			setError(msg);
		} finally {
			setDiscovering(false);
		}
	}

	async function onCreate() {
		if (!discovery || selected.size === 0) return;
		const interval = parseInterval(intervalRaw);
		const intervalProblem = intervalError(interval, minInterval);
		if (intervalProblem) {
			setError(intervalProblem);
			return;
		}
		const needsPath = requiresSelector(mode);
		if (needsPath && !cssSelector?.trim()) {
			setError(
				mode === "list_items"
					? "List items mode requires a CSS selector."
					: "JSON field mode requires a JSON path.",
			);
			return;
		}
		setCreating(true);
		setError(null);
		setResult(null);
		try {
			const ws = await ensureWorkspace();
			const urls = [...selected];
			setSubmittedUrls(urls);
			const ignore = parseLinesInput(ignoreSelectors);
			const ignoreRegex = parseLinesInput(ignoreRegexes);
			const res = await api.createMonitorsFromSitemap(ws, {
				url: discovery.url,
				urls,
				mode,
				css_selector: cssSelector || null,
				schedule_interval_minutes: interval!,
				js_required: mode === "visual" ? true : needsJs(mode) ? jsRequired : false,
				ignore_selectors: showsIgnore(mode) && ignore.length ? ignore : null,
				ignore_regexes: showsIgnoreRegexes(mode) && ignoreRegex.length ? ignoreRegex : null,
			});
			if (res.created_count > 0) {
				invalidateCachePrefix(cacheKeys.monitors(ws));
				invalidateCachePrefix(cacheKeys.usage(ws));
			}
			setResult(res);
		} catch (e) {
			setError(e instanceof Error ? e.message : "Failed to create monitors");
		} finally {
			setCreating(false);
		}
	}

	return (
		<Card className="mx-auto w-full max-w-2xl space-y-5">
			{result ? (
				<div className="space-y-3">
					<p className="text-sm font-medium text-[var(--semantic-success)]">
						Created {result.created_count} monitor
						{result.created_count === 1 ? "" : "s"}.
					</p>
					{result.skipped.length ? (
						<p className="text-xs text-[var(--ink-subtle)]">
							{result.skipped.length} skipped (duplicate URLs already
							monitored).
						</p>
					) : null}
					{result.errors.length ? (
						<div className="space-y-2 rounded-lg border border-[var(--danger)]/30 bg-[var(--danger)]/5 p-3">
							<p className="text-xs font-medium text-[var(--danger)]">
								{result.errors.length} failed — review the URL and reason below.
							</p>
							<ul className="max-h-48 space-y-1 overflow-y-auto text-xs text-[var(--ink-muted)]">
								{result.errors.map((item, index) => (
									<li key={`${item.row}-${index}`}>
										<span className="font-medium">
											{submittedUrls[Number(item.row)] ?? `Row ${item.row}`}:
										</span>{" "}{item.error}
									</li>
								))}
							</ul>
						</div>
					) : null}
					<div className="flex gap-2 pt-2">
						<Button type="button" onClick={onDone}>
							View monitors
						</Button>
						<Button type="button" variant="ghost" onClick={onCancel}>
							Back
						</Button>
					</div>
				</div>
			) : (
				<>
					<form
						onSubmit={(e) => {
							e.preventDefault();
							void onDiscover();
						}}
						className="space-y-2"
					>
						<Label htmlFor="site">Website URL</Label>
						<div className="flex flex-wrap gap-2">
							<Input
								id="site"
								name="site_url"
								type="url"
								autoComplete="off"
								spellCheck={false}
								required
								value={siteUrl}
								onChange={(e) => setSiteUrl(e.target.value)}
								placeholder="https://example.com/"
								className="flex-1"
							/>
							<Button type="submit" disabled={discovering}>
								{discovering ? "Discovering…" : "Discover"}
							</Button>
						</div>
						<p className="text-xs text-[var(--ink-subtle)]">
							Reads the site&apos;s sitemap.xml (or robots.txt) and lists the
							pages it contains.
						</p>
					</form>

					{error ? <ErrorBox message={error} /> : null}

					{discovery ? (
						<div className="space-y-4">
							<div className="flex items-center justify-between gap-3">
								<p className="text-sm text-[var(--ink-subtle)]">
									{discovery.count} page{discovery.count === 1 ? "" : "s"} found
								</p>
								<div className="flex gap-2">
									<Button
										type="button"
										variant="ghost"
										size="sm"
										onClick={() => toggleAll(true)}
									>
										Select all
									</Button>
									<Button
										type="button"
										variant="ghost"
										size="sm"
										onClick={() => toggleAll(false)}
									>
										Clear
									</Button>
								</div>
							</div>
							<div className="max-h-72 space-y-1 overflow-y-auto rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] p-2">
								{discovery.urls.map((u) => (
									<label
										key={u}
										className="flex cursor-pointer items-start gap-2.5 rounded-md px-2 py-1.5 text-sm hover:bg-[var(--surface-2)]"
									>
										<input
											type="checkbox"
											checked={selected.has(u)}
											onChange={() => toggleOne(u)}
											className="mt-0.5 h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
										/>
										<span className="min-w-0 break-all text-[var(--ink)]">
											{u}
										</span>
									</label>
								))}
							</div>

							<div className="grid gap-4 sm:grid-cols-2">
								<div>
									<Label htmlFor="sm-mode">Mode</Label>
									<Select
										id="sm-mode"
										value={mode}
										onChange={(e) => {
											const nextMode = e.target.value as MonitorMode;
											if (selectorLabel(nextMode) !== selectorLabel(mode)) setCssSelector(null);
											setMode(nextMode);
											if (nextMode === "visual") setJsRequired(true);
											if (!needsJs(nextMode)) setJsRequired(false);
										}}
									>
										{MONITOR_MODE_OPTIONS.filter((o) =>
											SITEMAP_IMPORT_MODES.includes(o.value),
										).map((o) => (
											<option key={o.value} value={o.value}>
												{o.optionLabel}
											</option>
										))}
									</Select>
								</div>
								<div>
									<Label htmlFor="sm-interval">
										Check interval (minutes, {minInterval}–
										{MAX_INTERVAL_MIN})
									</Label>
									<Input
										id="sm-interval"
										type="number"
										min={minInterval}
										max={MAX_INTERVAL_MIN}
										required
										value={intervalRaw}
										onChange={(e) => setIntervalRaw(e.target.value)}
									/>
									{intervalError(parseInterval(intervalRaw), minInterval) &&
									intervalRaw.trim() !== "" ? (
										<p className="mt-1 text-xs text-[var(--warning)]">
											{intervalError(parseInterval(intervalRaw), minInterval)}
										</p>
									) : null}
								</div>
							</div>
							{showsSelector(mode) ? (
								<div>
									<Label htmlFor="sm-listSelector">{selectorLabel(mode)}</Label>
									<Input
										id="sm-listSelector"
										required={requiresSelector(mode)}
										value={cssSelector ?? ""}
										onChange={(e) => setCssSelector(e.target.value || null)}
										placeholder={selectorPlaceholder(mode)}
									/>
									<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
										{selectorHelp(mode)}
									</p>
								</div>
							) : null}
							{needsJs(mode) ? (
								<label className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] px-3 py-2.5 text-sm text-[var(--ink)] transition hover:border-[var(--hairline-strong)]">
									<input
										type="checkbox"
										checked={mode === "visual" ? true : jsRequired}
										disabled={mode === "visual"}
										onChange={(e) => setJsRequired(e.target.checked)}
										className="h-4 w-4 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
									/>
									<span>JavaScript rendering required (Playwright)</span>
									{mode === "visual" ? (
										<span className="text-xs text-[var(--ink-subtle)]">
											— always on for visual diff
										</span>
									) : null}
								</label>
							) : null}

							{showsIgnore(mode) ? (
								<div className="space-y-4">
									<IgnoreRulesFields
										idPrefix="sm-"
										ignoreSelectors={ignoreSelectors}
										onIgnoreSelectorsChange={setIgnoreSelectors}
										ignoreRegexes={ignoreRegexes}
										onIgnoreRegexesChange={setIgnoreRegexes}
										showRegexes={showsIgnoreRegexes(mode)}
									/>
								</div>
							) : null}

							<div className="flex gap-2 border-t border-[var(--hairline)] pt-5">
								<Button
									type="button"
									onClick={() => {
										if (selected.size === 0) {
											setError("Select at least one URL to monitor.");
											return;
										}
										void onCreate();
									}}
									disabled={creating}
								>
									{creating
										? "Creating…"
										: `Create ${selected.size || ""} monitor${selected.size === 1 ? "" : "s"}`}
								</Button>
								<Button type="button" variant="ghost" onClick={onCancel}>
									Cancel
								</Button>
							</div>
						</div>
					) : null}
				</>
			)}
		</Card>
	);
}
