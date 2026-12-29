"use client";

import dynamic from "next/dynamic";
import { useParams, useRouter } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";
import {
	Button,
	Card,
	ErrorBox,
	Input,
	Label,
	PageHeader,
	Spinner,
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
import { alertConfigPatch } from "@/lib/alert-config";
import { api } from "@/lib/api";
import {
	needsJs,
	selectorLabel,
	showsIgnore,
	showsIgnoreRegexes,
} from "@/lib/modes";
import {
	DEFAULT_MIN_INTERVAL_MIN,
	formatTagsInput,
	normalizeUrl,
	parseTagsInput,
	validateMonitorSubmission,
} from "@/lib/monitor-form";
import {
	useMonitorBrandLookup,
	useUnsavedChangesWarning,
} from "@/lib/use-monitor-brand-lookup";
import type { Monitor, MonitorMode, Usage } from "@/lib/types";
import { ensureWorkspace } from "@/lib/workspace";
import { keysForMode } from "@/lib/thresholds";
import { fetchCached, invalidateCachePrefix } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";

const SelectorPicker = dynamic(
	() => import("@/components/selector-picker").then((m) => m.SelectorPicker),
	{ ssr: false },
);

function canonicalConfig(cfg: Record<string, unknown> | null): string {
	if (!cfg) return "{}";
	const sorted: Record<string, unknown> = {};
	for (const k of Object.keys(cfg).sort()) {
		sorted[k] = cfg[k];
	}
	return JSON.stringify(sorted);
}

export default function EditMonitorPage() {
	usePageTitle("Edit monitor");
	const params = useParams<{ id: string }>();
	return <EditMonitorInner key={params.id} monitorId={params.id} />;
}

function EditMonitorInner({ monitorId }: { monitorId: string }) {
	const router = useRouter();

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
	const [error, setError] = useState<string | null>(null);
	const [loading, setLoading] = useState(true);
	const [saving, setSaving] = useState(false);
	const minInterval = usage?.min_check_interval_minutes ?? DEFAULT_MIN_INTERVAL_MIN;
	const {
		brand,
		brandHeroIdx,
		setBrandHeroIdx,
		brandLoading,
		lookupBrand,
		seedFromMonitor,
	} = useMonitorBrandLookup({
		url,
		mode,
		name,
		onSuggestTitle: setName,
		originalMonitor: monitor,
		clearOnEmpty: false,
	});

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
				seedFromMonitor(m);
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
	}, [monitorId, seedFromMonitor]);

	useUnsavedChangesWarning(
		Boolean(
			monitor &&
			!saving &&
			(name.trim() !== monitor.name ||
				url.trim() !== monitor.url ||
				mode !== ((monitor.mode as MonitorMode) || "page_content") ||
				intervalRaw !== String(monitor.schedule_interval_minutes) ||
				jsRequired !== Boolean(monitor.js_required) ||
				screenshotsEnabled !== Boolean(monitor.screenshots_enabled) ||
				tagsRaw !== formatTagsInput(monitor.tags) ||
				watchNote !== (monitor.watch_note ?? "") ||
				semanticTrigger !== (monitor.semantic_trigger ?? "") ||
				canonicalConfig(alertConfig) !==
					canonicalConfig((monitor.alert_config as Record<string, unknown> | null) ?? null) ||
				(cssSelector ?? "") !== (monitor.css_selector ?? "") ||
				waitSelector.trim() !== (monitor.wait_selector ?? "") ||
				httpMethod !== (monitor.http_method === "POST" ? "POST" : "GET") ||
				requestBody !== (monitor.request_body ?? "") ||
				Boolean(headersRaw.trim()) ||
				clearStoredHeaders),
		),
	);

	async function onSubmit(e: FormEvent) {
		e.preventDefault();
		if (!workspaceId) return;
		const check = validateMonitorSubmission({
			url,
			mode,
			cssSelector,
			intervalRaw,
			minInterval,
			timeoutRaw,
			allowEmptyTimeout: true,
			headersRaw,
			parseHeaders: !clearStoredHeaders,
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
			await api.updateMonitor(workspaceId, monitorId, {
				name: name.trim() || monitor?.name || "",
				url: finalUrl,
				mode,
				css_selector: cssSelector || null,
				schedule_interval_minutes: interval,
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
							...(!clearStoredHeaders && headers ? { request_headers: headers } : {}),
						}
					: mode !== monitor?.mode
						? { http_method: "GET" as const, request_body: null, request_headers: {} }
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
					<MonitorNameField value={name} onChange={setName} />
					<MonitorUrlField
						url={url}
						onChange={setUrl}
						onBlur={() => lookupBrand()}
						mode={mode}
						brandLoading={brandLoading}
					/>
					<MonitorBrandPreview
						brand={brand}
						brandHeroIdx={brandHeroIdx}
						onHeroError={() => setBrandHeroIdx((i) => i + 1)}
						url={url}
						mode={mode}
						fallbackName={monitor.name}
						variant="edit"
					/>
					<MonitorModeField
						value={mode}
						onChange={(m) => {
							if (selectorLabel(m) !== selectorLabel(mode)) setCssSelector(null);
							setMode(m);
							setAlertConfig((prev) => {
								if (!prev) return null;
								const allowed = new Set<string>(keysForMode(m));
								const entries = Object.entries(prev).filter(([k]) => allowed.has(k));
								return entries.length > 0 ? Object.fromEntries(entries) : null;
							});
							if (m === "security_scan") {
								setIntervalRaw(String(Math.max(1440, minInterval)));
							}
							if (m === "visual") {
								setJsRequired(true);
								setScreenshotsEnabled(true);
							} else if (mode === "visual") {
								setJsRequired(false);
								setScreenshotsEnabled(false);
							}
							if (!needsJs(m)) setJsRequired(false);
						}}
					/>
					<MonitorIntervalField
						value={intervalRaw}
						onChange={setIntervalRaw}
						minInterval={minInterval}
					/>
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
					<MonitorJsOrNoticeField
						mode={mode}
						jsRequired={jsRequired}
						onJsRequiredChange={setJsRequired}
						title="JavaScript rendering required"
					/>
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
					<MonitorIntentFields
						watchNote={watchNote}
						onWatchNoteChange={setWatchNote}
						semanticTrigger={semanticTrigger}
						onSemanticTriggerChange={setSemanticTrigger}
					/>
					<ThresholdEditor mode={mode} value={alertConfig} onChange={setAlertConfig} />
					<MonitorSelectorField
						mode={mode}
						value={cssSelector}
						onChange={setCssSelector}
						onOpenPicker={() => setPickerOpen(true)}
					/>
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
