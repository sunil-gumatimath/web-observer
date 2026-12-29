"use client";

import dynamic from "next/dynamic";
import { useRouter } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";
import {
	Button,
	Card,
	ErrorBox,
	Input,
	Label,
	PageHeader,
	SegmentedControl,
} from "@/components/ui";
import { ThresholdEditor } from "@/components/threshold-editor";
import {
	HttpRequestFields,
	IgnoreRulesFields,
	MonitorBrandPreview,
	MonitorIntentFields,
	MonitorIntervalField,
	MonitorJsOrNoticeField,
	MonitorModeField,
	MonitorNameField,
	MonitorSelectorField,
	MonitorUrlField,
	ScreenshotsToggleField,
	TagsField,
	TimeoutSecondsField,
	WaitSelectorField,
} from "@/components/monitor-form-fields";
import { api } from "@/lib/api";
import type {
	MonitorCreateInput,
	MonitorMode,
	SitemapDiscovery as SitemapDiscoveryResult,
	SitemapImportResult,
	Usage,
	WorkspaceMemberRow,
} from "@/lib/types";
import {
	needsJs,
	SITEMAP_IMPORT_MODES,
	selectorLabel,
	showsIgnore,
	showsIgnoreRegexes,
} from "@/lib/modes";
import {
	DEFAULT_MIN_INTERVAL_MIN,
	DEFAULT_TIMEOUT_SEC,
	normalizeUrl,
	parseTagsInput,
	validateMonitorSubmission,
} from "@/lib/monitor-form";
import {
	useMonitorBrandLookup,
	useUnsavedChangesWarning,
} from "@/lib/use-monitor-brand-lookup";
import { ensureWorkspace, getCachedMe } from "@/lib/workspace";
import { keysForMode } from "@/lib/thresholds";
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
	// Adding an alert email creates a notification channel, which the API
	// restricts to workspace admins/owners. null = role not loaded yet.
	const [canManageAlertEmail, setCanManageAlertEmail] = useState<boolean | null>(null);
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
	const [error, setError] = useState<string | null>(null);
	const [saving, setSaving] = useState(false);
	const minInterval = usage?.min_check_interval_minutes ?? DEFAULT_MIN_INTERVAL_MIN;
	const {
		brand,
		brandHeroIdx,
		setBrandHeroIdx,
		brandLoading,
		lookupBrand,
	} = useMonitorBrandLookup({
		url,
		mode,
		name,
		onSuggestTitle: setName,
	});

	useEffect(() => {
		let cancelled = false;
		(async () => {
			try {
				const ws = await ensureWorkspace();
				try {
					const u = await fetchCached(cacheKeys.usage(ws), () => api.getUsage(ws));
					if (!cancelled) setUsage(u);
				} catch {
					// Usage is advisory for the min interval hint; keep default fallback.
				}
				// Same role lookup as the notification-channels panel.
				const [me, members] = await Promise.all([
					getCachedMe({ maxAgeMs: 30_000 }),
					fetchCached<WorkspaceMemberRow[]>(
						cacheKeys.members(ws),
						() => api.listMembers(ws),
						{ maxAgeMs: 30_000 },
					),
				]);
				if (!cancelled) {
					const role = members.find((m) => m.user_id === me?.id)?.role;
					setCanManageAlertEmail(
						Boolean(me?.is_internal) || role === "owner" || role === "admin",
					);
				}
			} catch {
				// If the role lookup fails, leave the field disabled rather than
				// letting a member submit an email the API will reject with 403.
				if (!cancelled) setCanManageAlertEmail(false);
			}
		})();
		return () => {
			cancelled = true;
		};
	}, []);

	useUnsavedChangesWarning(
		Boolean(
			name.trim() ||
				url.trim() ||
				cssSelector?.trim() ||
				mode !== "page_content" ||
				intervalRaw !== "60" ||
				jsRequired ||
				screenshotsEnabled ||
				tagsRaw.trim() ||
				watchNote.trim() ||
				semanticTrigger.trim() ||
				(alertConfig && Object.keys(alertConfig).length > 0),
		) && !saving,
	);

	function applyModeSelection(nextMode: MonitorMode, intervalOverride?: number) {
		if (selectorLabel(nextMode) !== selectorLabel(mode)) {
			setCssSelector(null);
		}
		setMode(nextMode);
		setAlertConfig((prev) => {
			if (!prev) return null;
			const allowed = new Set<string>(keysForMode(nextMode));
			const entries = Object.entries(prev).filter(([k]) => allowed.has(k));
			return entries.length > 0 ? Object.fromEntries(entries) : null;
		});
		if (intervalOverride !== undefined) {
			setIntervalRaw(String(Math.max(intervalOverride, minInterval)));
		} else if (nextMode === "security_scan") {
			setIntervalRaw(String(Math.max(1440, minInterval)));
		}
		if (nextMode === "visual") {
			setJsRequired(true);
			setScreenshotsEnabled(true);
		} else if (mode === "visual") {
			setJsRequired(false);
			setScreenshotsEnabled(false);
		} else if (intervalOverride !== undefined) {
			setJsRequired(false);
		}
		if (!needsJs(nextMode)) {
			setJsRequired(false);
		}
	}

	async function onSubmit(e: FormEvent) {
		e.preventDefault();
		const check = validateMonitorSubmission({
			url,
			mode,
			cssSelector,
			intervalRaw,
			minInterval,
			timeoutRaw,
			headersRaw,
			ignoreSelectorsRaw: ignoreSelectors,
			ignoreRegexesRaw: ignoreRegexes,
		});
		if (!check.ok) {
			setError(check.error);
			if (check.focusId) document.getElementById(check.focusId)?.focus();
			return;
		}
		const { interval, timeout, finalUrl, headers, ignoreSelectors: ignore, ignoreRegexes: ignoreRegex } = check.data;
		setSaving(true);
		setError(null);
		try {
			const ws = await ensureWorkspace();
			const payload: MonitorCreateInput & { timeout_seconds?: number } = {
				name: name.trim() || brand?.title || finalUrl.replace(/^https?:\/\//, ""),
				url: finalUrl,
				mode,
				css_selector: cssSelector || null,
				schedule_interval_minutes: interval,
				timeout_seconds: timeout!,
				notification_email: canManageAlertEmail ? email || undefined : undefined,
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
				...(mode === "json_field" && headers ? { request_headers: headers } : {}),
				run_now: runNow,
			};
			const monitor = await api.createMonitor(ws, payload);
			invalidateCachePrefix(cacheKeys.monitors(ws));
			invalidateCachePrefix(cacheKeys.usage(ws));
			// run_now is handled server-side in the same POST to avoid a second
			// round-trip (~0.7s saved). No second await here — navigate immediately.
			router.push(runNow ? `/monitors/${monitor.id}?fresh=1` : `/monitors/${monitor.id}`);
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
						<MonitorNameField
							value={name}
							onChange={setName}
							placeholder="e.g. My monitor name"
						/>
						<MonitorUrlField
							url={url}
							onChange={setUrl}
							onBlur={() => lookupBrand()}
							mode={mode}
							brandLoading={brandLoading}
							placeholder="https://example.com/pricing or example.com"
						/>
						<MonitorBrandPreview
							brand={brand}
							brandHeroIdx={brandHeroIdx}
							onHeroError={() => setBrandHeroIdx((i) => i + 1)}
							url={url}
							mode={mode}
							fallbackName={name}
							brandLoading={brandLoading}
							variant="create"
						/>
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
						<MonitorModeField value={mode} onChange={(m) => applyModeSelection(m)} />
						<MonitorIntervalField
							value={intervalRaw}
							onChange={setIntervalRaw}
							minInterval={minInterval}
						/>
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
								disabled={canManageAlertEmail !== true}
								aria-describedby={
									canManageAlertEmail === false ? "email-admin-note" : undefined
								}
							/>
							{canManageAlertEmail === false ? (
								<p id="email-admin-note" className="mt-1 text-xs text-[var(--ink-subtle)]">
									Only workspace admins can add alert email channels. You can
									still create this monitor; ask an admin to add alert emails.
								</p>
							) : null}
						</div>
						<MonitorJsOrNoticeField
							mode={mode}
							jsRequired={jsRequired}
							onJsRequiredChange={setJsRequired}
							title="Load page with JavaScript"
							description="Use for sites that need JavaScript to show their content."
							omitSecurityScanNotice
						/>
						<ScreenshotsToggleField
							mode={mode}
							checked={screenshotsEnabled}
							onChange={setScreenshotsEnabled}
						/>
						<TagsField value={tagsRaw} onChange={setTagsRaw} />
						<MonitorSelectorField
							mode={mode}
							value={cssSelector}
							onChange={setCssSelector}
							onOpenPicker={() => setPickerOpen(true)}
						/>
						<details className="rounded-lg border border-[var(--hairline)] px-3.5">
							<summary className="cursor-pointer py-3 text-sm font-medium text-[var(--ink)] marker:text-[var(--ink-muted)]">
								Advanced options
								<span className="ml-2 text-xs font-normal text-[var(--ink-subtle)]">
									Alert filters and ignored content
								</span>
							</summary>
							<div className="space-y-5 pb-4">
								<MonitorIntentFields
									watchNote={watchNote}
									onWatchNoteChange={setWatchNote}
									semanticTrigger={semanticTrigger}
									onSemanticTriggerChange={setSemanticTrigger}
								/>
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
		const check = validateMonitorSubmission({
			url: discovery.url,
			mode,
			cssSelector,
			intervalRaw,
			minInterval,
			timeoutRaw: "",
			allowEmptyTimeout: true,
			headersRaw: "",
			parseHeaders: false,
			ignoreSelectorsRaw: ignoreSelectors,
			ignoreRegexesRaw: ignoreRegexes,
		});
		if (!check.ok) {
			setError(check.error);
			return;
		}
		const { interval, ignoreSelectors: ignore, ignoreRegexes: ignoreRegex } = check.data;
		setCreating(true);
		setError(null);
		setResult(null);
		try {
			const ws = await ensureWorkspace();
			const urls = [...selected];
			setSubmittedUrls(urls);
			const res = await api.createMonitorsFromSitemap(ws, {
				url: discovery.url,
				urls,
				mode,
				css_selector: cssSelector || null,
				schedule_interval_minutes: interval,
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
								<MonitorModeField
									id="sm-mode"
									value={mode}
									allowedModes={SITEMAP_IMPORT_MODES}
									showHint={false}
									onChange={(nextMode) => {
										if (selectorLabel(nextMode) !== selectorLabel(mode)) setCssSelector(null);
										setMode(nextMode);
										if (nextMode === "visual") setJsRequired(true);
										if (!needsJs(nextMode)) setJsRequired(false);
									}}
								/>
								<MonitorIntervalField
									id="sm-interval"
									value={intervalRaw}
									onChange={setIntervalRaw}
									minInterval={minInterval}
								/>
							</div>
							<MonitorSelectorField
								id="sm-listSelector"
								mode={mode}
								value={cssSelector}
								onChange={setCssSelector}
							/>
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
