"use client";

import dynamic from "next/dynamic";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
	Button,
	Card,
	ErrorBox,
	Input,
	Label,
	PageHeader,
	Select,
	Spinner,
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
import { alertConfigPatch } from "@/lib/alert-config";
import { api } from "@/lib/api";
import { brandLogoUrl, brandPreviewUrl, normalizeBrandLookupUrl } from "@/lib/brand";
import {
	isReadmeMode,
	MONITOR_MODE_OPTIONS,
	needsJs,
	requiresSelector,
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
	formatTagsInput,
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
import type { Monitor, MonitorMode, Usage } from "@/lib/types";
import { ensureWorkspace } from "@/lib/workspace";
import { fetchCached, invalidateCachePrefix } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";

const SelectorPicker = dynamic(
	() => import("@/components/selector-picker").then((m) => m.SelectorPicker),
	{ ssr: false },
);

export default function EditMonitorPage() {
	usePageTitle("Edit monitor");
	const params = useParams<{ id: string }>();
	const router = useRouter();
	const monitorId = params.id;

	const [workspaceId, setWorkspaceId] = useState<string | null>(null);
	const [usage, setUsage] = useState<Usage | null>(null);
	const [monitor, setMonitor] = useState<Monitor | null>(null);
	const [name, setName] = useState("");
	const [url, setUrl] = useState("");
	const [mode, setMode] = useState<MonitorMode>("page_content");
	const [intervalRaw, setIntervalRaw] = useState("60");
	const [timezone, setTimezone] = useState("UTC");
	const [timeoutRaw, setTimeoutRaw] = useState("");
	const [jsRequired, setJsRequired] = useState(false);
	const [waitSelector, setWaitSelector] = useState("");
	const [httpMethod, setHttpMethod] = useState<"GET" | "POST">("GET");
	const [headersRaw, setHeadersRaw] = useState("");
	const [clearStoredHeaders, setClearStoredHeaders] = useState(false);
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
	const [brand, setBrand] = useState<{
		title?: string | null;
		description?: string | null;
		logo_url?: string | null;
		hero_url?: string | null;
		logo_candidates?: string[];
		hero_candidates?: string[];
	} | null>(null);
	const [brandHeroIdx, setBrandHeroIdx] = useState(0);
	const [brandLoading, setBrandLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const [loading, setLoading] = useState(true);
	const [saving, setSaving] = useState(false);
	const minInterval = usage?.min_check_interval_minutes ?? DEFAULT_MIN_INTERVAL_MIN;
	const nameRef = useRef(name);
	useEffect(() => {
		nameRef.current = name;
	}, [name]);
	const lookupSeqRef = useRef(0);
	const lookupAbortRef = useRef<AbortController | null>(null);
	const skipInitialLookupRef = useRef<{ url: string; mode: MonitorMode } | null>(null);

	useEffect(() => {
		let cancelled = false;
		(async () => {
			try {
				const ws = await ensureWorkspace();
				if (cancelled) return;
				setWorkspaceId(ws);
				const [m, u] = await Promise.all([
					api.getMonitor(ws, monitorId),
					fetchCached(cacheKeys.usage(ws), () => api.getUsage(ws)).catch(() => null),
				]);
				if (cancelled) return;
				if (u) setUsage(u);
				setMonitor(m);
				setName(m.name);
				const loadedMode = (m.mode as MonitorMode) || "page_content";
				setUrl(m.url);
				setMode(loadedMode);
				setIntervalRaw(String(m.schedule_interval_minutes));
				setTimezone(m.timezone);
				const initialTimeout = m.timeout_seconds;
				setTimeoutRaw(initialTimeout != null ? String(initialTimeout) : "");
				setJsRequired(Boolean(m.js_required));
				setWaitSelector(m.wait_selector ?? "");
				setHttpMethod(m.http_method === "POST" ? "POST" : "GET");
				setRequestBody(m.request_body ?? "");
				setHeadersRaw("");
				setClearStoredHeaders(false);
				setScreenshotsEnabled(Boolean(m.screenshots_enabled));
				setTagsRaw(formatTagsInput(m.tags));
				setWatchNote(m.watch_note ?? "");
				setSemanticTrigger(m.semantic_trigger ?? "");
				setIgnoreSelectors((m.ignore_selectors ?? []).join("\n"));
				setIgnoreRegexes((m.ignore_regexes ?? []).join("\n"));
				setCssSelector(m.css_selector ?? null);
				setAlertConfig((m.alert_config as Record<string, unknown> | null) ?? null);
				if (m.brand) {
					skipInitialLookupRef.current = { url: m.url, mode: loadedMode };
					setBrandHeroIdx(0);
					setBrand({
						title: m.brand.title,
						description: m.brand.description,
						logo_url: brandLogoUrl(m.brand),
						hero_url: brandPreviewUrl(m.brand),
					});
				}
			} catch (e) {
				if (!cancelled)
					setError(e instanceof Error ? e.message : "Failed to load monitor");
			} finally {
				if (!cancelled) setLoading(false);
			}
		})();
		return () => {
			cancelled = true;
		};
	}, [monitorId]);

	const lookupBrand = useCallback(async (rawUrl?: string) => {
		const candidate = normalizeBrandLookupUrl(rawUrl ?? url, mode);
		if (!candidate) return;
		const orig = monitor ? normalizeBrandLookupUrl(monitor.url, mode) : null;
		if (orig && candidate === orig && monitor?.brand) {
			setBrandHeroIdx(0);
			setBrand({
				title: monitor.brand.title,
				description: monitor.brand.description,
				logo_url: brandLogoUrl(monitor.brand),
				hero_url: brandPreviewUrl(monitor.brand),
			});
			return;
		}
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
		} catch {
			if (ac.signal.aborted || lookupSeqRef.current !== seq) return;
			if (orig && candidate === orig && monitor?.brand) {
				setBrandHeroIdx(0);
				setBrand({
					title: monitor.brand.title,
					description: monitor.brand.description,
					logo_url: brandLogoUrl(monitor.brand),
					hero_url: brandPreviewUrl(monitor.brand),
				});
			} else {
				setBrand(null);
			}
		} finally {
			if (lookupSeqRef.current === seq) setBrandLoading(false);
		}
	}, [url, mode, monitor]);

	// Auto-lookup brand on URL change with debounce (supports GitHub shorthands in readme mode)
	useEffect(() => {
		const initial = skipInitialLookupRef.current;
		if (initial && initial.url === url && initial.mode === mode) {
			return;
		}
		skipInitialLookupRef.current = null;
		const candidate = normalizeBrandLookupUrl(url, mode);
		if (!candidate) {
			lookupSeqRef.current += 1;
			lookupAbortRef.current?.abort();
			const timer = setTimeout(() => {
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
		if (!monitor || saving) return;
		const isDirty =
			name.trim() !== monitor.name ||
			url.trim() !== monitor.url ||
			(cssSelector ?? "") !== (monitor.css_selector ?? "") ||
			waitSelector.trim() !== (monitor.wait_selector ?? "") ||
			httpMethod !== (monitor.http_method === "POST" ? "POST" : "GET") ||
			requestBody !== (monitor.request_body ?? "") ||
			Boolean(headersRaw.trim()) ||
			clearStoredHeaders;
		if (!isDirty) return;
		const onBeforeUnload = (e: BeforeUnloadEvent) => {
			e.preventDefault();
			e.returnValue = "";
		};
		window.addEventListener("beforeunload", onBeforeUnload);
		return () => window.removeEventListener("beforeunload", onBeforeUnload);
	}, [
		monitor,
		name,
		url,
		cssSelector,
		waitSelector,
		httpMethod,
		requestBody,
		headersRaw,
		clearStoredHeaders,
		saving,
	]);

	async function onSubmit(e: FormEvent) {
		e.preventDefault();
		if (!workspaceId) return;
		const interval = parseInterval(intervalRaw);
		const intervalProblem = intervalError(interval, minInterval);
		if (intervalProblem) {
			setError(intervalProblem);
			document.getElementById("interval")?.focus();
			return;
		}
		const timeoutProblem = timeoutError(timeoutRaw, { allowEmpty: true });
		if (timeoutProblem) {
			setError(timeoutProblem);
			document.getElementById("timeoutSeconds")?.focus();
			return;
		}
		const timeout = timeoutRaw.trim() ? parseTimeout(timeoutRaw) : null;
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
				mode === "json_field" && !clearStoredHeaders
					? parseHeadersInput(headersRaw)
					: { headers: null, error: null };
			if (parsedHeaders.error) {
				setError(parsedHeaders.error);
				setSaving(false);
				return;
			}
			const ignore = parseLinesInput(ignoreSelectors);
			const ignoreRegex = parseLinesInput(ignoreRegexes);
			await api.updateMonitor(workspaceId, monitorId, {
				name: name.trim() || monitor?.name || "",
				url: finalUrl,
				mode,
				css_selector: cssSelector || null,
				schedule_interval_minutes: interval!,
				timezone,
				...(timeout != null ? { timeout_seconds: timeout } : {}),
				js_required: mode === "visual" ? true : needsJs(mode) ? jsRequired : false,
				wait_selector:
					mode === "visual" || (needsJs(mode) && jsRequired)
						? waitSelector.trim() || null
						: null,
				...(clearStoredHeaders ? { request_headers: {} } : {}),
				...(mode === "json_field"
					? {
							http_method: httpMethod,
							request_body: httpMethod === "POST" ? requestBody || null : null,
							...(!clearStoredHeaders && parsedHeaders.headers
								? { request_headers: parsedHeaders.headers }
								: {}),
						}
					: mode !== monitor?.mode
						? { http_method: "GET" as const, request_body: null }
						: {}),
				screenshots_enabled: mode === "visual" ? true : screenshotsEnabled,
				tags: parseTagsInput(tagsRaw),
				watch_note: watchNote.trim() || null,
				semantic_trigger: semanticTrigger.trim() || null,
				ignore_selectors: showsIgnore(mode) ? ignore : [],
				ignore_regexes: showsIgnoreRegexes(mode) ? ignoreRegex : [],
				// Always send alert_config: omitting the key leaves the old
				// thresholds in place when the editor is blanked.
				...alertConfigPatch(alertConfig),
			});
			invalidateCachePrefix(cacheKeys.monitors(workspaceId));
			router.push(`/monitors/${monitorId}`);
		} catch (err) {
			setError(err instanceof Error ? err.message : "Failed to update monitor");
			setSaving(false);
		}
	}

	if (loading) return <Spinner />;
	if (!monitor) return <ErrorBox message={error ?? "Monitor not found"} />;

	return (
		<div>
			<PageHeader
				title={`Edit: ${monitor.name}`}
				description="Changing URL, mode, or path creates a new baseline (no alert on next success)."
			/>
			{error ? <ErrorBox message={error} /> : null}

			<Card className="max-w-xl">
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
							type="text"
							value={url}
							onBlur={() => lookupBrand()}
							onChange={(e) => setUrl(e.target.value)}
							placeholder={isReadmeMode(mode) ? "owner/repo or https://github.com/owner/repo" : undefined}
						/>
						{isReadmeMode(mode) ? (
							<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
								Tracks the repository&apos;s <code>README.md</code> — any doc change on the default branch triggers a diff &amp; alert.
							</p>
						) : null}
					</div>
					{brand ? (() => {
						const lookupTarget = normalizeBrandLookupUrl(url, mode) || url;
						const heroCandidates = brand.hero_candidates?.length
							? brand.hero_candidates
							: brand.hero_url
								? [brand.hero_url]
								: [];
						const heroSrc = brandHeroIdx < heroCandidates.length ? heroCandidates[brandHeroIdx]! : null;
						return (
							<div className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] p-3.5">
								<div className="flex items-start gap-3">
									<BrandLogo
										brand={{ logo_url: brand.logo_url }}
										extraFallbacks={brand.logo_candidates}
										name={brand.title || name || monitor.name}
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
											<p className="text-xs text-[var(--ink-subtle)]">No brand description detected.</p>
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
											onError={() => setBrandHeroIdx((i) => i + 1)}
											className="max-h-48 w-full object-cover object-top"
										/>
									</div>
								) : null}
							</div>
						);
					})() : null}
					<div>
						<Label htmlFor="mode">Mode</Label>
						<Select
							id="mode"
							value={mode}
							onChange={(e) => {
								const m = e.target.value as MonitorMode;
								if (selectorLabel(m) !== selectorLabel(mode)) setCssSelector(null);
								setMode(m);
								if (m === "security_scan") {
									setIntervalRaw(String(Math.max(1440, minInterval)));
								}
								if (m === "visual") {
									setJsRequired(true);
									setScreenshotsEnabled(true);
								}
								if (!needsJs(m)) setJsRequired(false);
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
						<Label htmlFor="tz">Timezone</Label>
						<Input
							id="tz"
							name="timezone"
							autoComplete="off"
							spellCheck={false}
							value={timezone}
							onChange={(e) => setTimezone(e.target.value)}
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
							JavaScript rendering required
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
							Site links mode reads the sitemap over HTTP and watches for added
							or removed URLs.
						</p>
					) : mode === "security_scan" ? (
						<p className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] px-3 py-2 text-xs text-[var(--ink-subtle)]">
							Security scan uses Cloudflare URL Scanner. It requires the server token; run daily or less often.
						</p>
					) : mode === "html_meta" ? (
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
					<TimeoutSecondsField
						value={timeoutRaw}
						onChange={setTimeoutRaw}
						allowEmpty
					/>
					{mode === "visual" || (needsJs(mode) && jsRequired) ? (
						<WaitSelectorField value={waitSelector} onChange={setWaitSelector} />
					) : null}
					{mode === "json_field" ? (
						<HttpRequestFields
							httpMethod={httpMethod}
							onHttpMethodChange={setHttpMethod}
							headersRaw={headersRaw}
							onHeadersRawChange={setHeadersRaw}
							configuredHeaderNames={monitor?.configured_header_names ?? null}
							clearStoredHeaders={clearStoredHeaders}
							onClearStoredHeadersChange={setClearStoredHeaders}
							requestBody={requestBody}
							onRequestBodyChange={setRequestBody}
						/>
					) : null}
					<div>
						<Label htmlFor="watch">Watch note (optional)</Label>
						<Input
							id="watch"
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
							value={semanticTrigger}
							onChange={(e) => setSemanticTrigger(e.target.value)}
							placeholder="e.g. Alert only if pricing increases or a new tier is added"
						/>
						<p className="mt-1 text-xs text-[var(--ink-subtle)]">
							Requires a configured LLM. Non-matching changes are filtered out; if AI evaluation is unavailable or fails, the change is allowed through (fail-open).
						</p>
					</div>
					<ThresholdEditor mode={mode} value={alertConfig} onChange={setAlertConfig} />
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
					{showsIgnore(mode) ? (
						<IgnoreRulesFields
							ignoreSelectors={ignoreSelectors}
							onIgnoreSelectorsChange={setIgnoreSelectors}
							ignoreRegexes={ignoreRegexes}
							onIgnoreRegexesChange={setIgnoreRegexes}
							showRegexes={showsIgnoreRegexes(mode)}
						/>
					) : null}
					<div className="flex gap-2 border-t border-[var(--hairline)] pt-5">
						<Button type="submit" disabled={saving}>
							{saving ? "Saving…" : "Save changes"}
						</Button>
						<Button
							type="button"
							variant="ghost"
							onClick={() => router.push(`/monitors/${monitorId}`)}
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
		</div>
	);
}
