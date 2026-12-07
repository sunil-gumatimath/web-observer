"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import {
	Badge,
	Button,
	buttonClass,
	Card,
	CategoryBadge,
	ErrorBox,
	PageHeader,
	SectionTitle,
	Spinner,
} from "@/components/ui";
import { BrandLogo } from "@/components/brand-logo";
import { GithubDiff } from "@/components/github-diff";
import { VisualDiff } from "@/components/visual-diff";
import { DiffAiAssistant } from "@/components/diff-ai-assistant";
import { api, brandAssetUrl, screenshotUrl } from "@/lib/api";
import type {
	ChangeEventDetail,
	Monitor,
	MonitorMode,
	MonitorRun,
	SnapshotAccess,
} from "@/lib/types";
import { LIST_DIFF_MODES } from "@/lib/modes";
import { ensureWorkspace } from "@/lib/workspace";
import { invalidateCachePrefix } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";
import { composeHeadline, parseSummaryParts } from "@/lib/summary";

export default function ChangeDetailPage() {
	usePageTitle("Change detail");

	const params = useParams<{ id: string }>();
	const [workspaceId, setWorkspaceId] = useState<string | null>(null);
	const [change, setChange] = useState<ChangeEventDetail | null>(null);
	const [error, setError] = useState<string | null>(null);
	const [loading, setLoading] = useState(true);
	const [busy, setBusy] = useState(false);
	const [prevSnap, setPrevSnap] = useState<SnapshotAccess | null>(null);
	const [newSnap, setNewSnap] = useState<SnapshotAccess | null>(null);
	const [run, setRun] = useState<MonitorRun | null>(null);
	const [monitor, setMonitor] = useState<Monitor | null>(null);
	const [aiSummariesEnabled, setAiSummariesEnabled] = useState(false);
	const [assistantError, setAssistantError] = useState<string | null>(null);
	const [reloadNonce, setReloadNonce] = useState(0);
	const isListDiff = LIST_DIFF_MODES.includes(
		(monitor?.mode ?? change?.mode) as MonitorMode,
	);
	useEffect(() => {
		let cancelled = false;
		(async () => {
			setLoading(true);
			setError(null);
			setChange(null);
			setPrevSnap(null);
			setNewSnap(null);
			setRun(null);
			setMonitor(null);
			try {
				const ws = await ensureWorkspace();
				let settingsError: string | null = null;
				const [c, settings] = await Promise.all([
					api.getChange(ws, params.id),
					api.getWorkspaceSettings(ws).catch(() => {
						settingsError = "AI availability could not be checked.";
						return null;
					}),
				]);
				if (!cancelled) {
					setWorkspaceId(ws);
					setChange(c);
					setAiSummariesEnabled(settings?.ai_assistant_available === true);
					setAssistantError(settingsError);
				}
				// Start secondary metadata fetches immediately instead of waiting for a
				// separate render cycle.
				void api.getMonitor(ws, c.monitor_id).then((m) => { if (!cancelled) setMonitor(m); }).catch(() => {});
				if (c.previous_snapshot_id) {
					void api.getSnapshot(ws, c.previous_snapshot_id).then((s) => { if (!cancelled) setPrevSnap(s); }).catch(() => {});
				}
				void api.getSnapshot(ws, c.new_snapshot_id).then((s) => { if (!cancelled) setNewSnap(s); }).catch(() => {});
				if (c.run_id) {
					void api.getRun(ws, c.run_id).then((r) => { if (!cancelled) setRun(r); }).catch(() => {});
				}
				// Opening a change directly (e.g. from an email link) marks it read.
				if (!c.is_read) {
					api.markChangeRead(ws, c.id, true)
						.then(() => {
							invalidateCachePrefix(`alerts:${ws}:`);
							invalidateCachePrefix(cacheKeys.alertsSummary(ws));
						})
						.catch(() => {});
				}
			} catch (e) {
				if (!cancelled)
					setError(e instanceof Error ? e.message : "Failed to load change");
			} finally {
				if (!cancelled) setLoading(false);
			}
		})();
		return () => {
			cancelled = true;
		};
	}, [params.id, reloadNonce]);

	async function toggleNoise() {
		if (!workspaceId || !change) return;
		setBusy(true);
		setError(null);
		try {
			const updated = await api.markChangeNoise(
				workspaceId,
				change.id,
				!change.is_noise,
			);
			invalidateCachePrefix(`alerts:${workspaceId}:`);
			invalidateCachePrefix(cacheKeys.alertsSummary(workspaceId));
			invalidateCachePrefix(`activity:${workspaceId}:`);
			setChange({
				...change,
				is_noise: updated.is_noise,
				ai_summary: updated.ai_summary,
			});
		} catch (e) {
			setError(e instanceof Error ? e.message : "Failed to update noise flag");
		} finally {
			setBusy(false);
		}
	}

	if (loading) return <Spinner />;
	if (error && !change) {
		return (
			<div className="space-y-3">
				<ErrorBox message={error} />
				<div className="flex flex-wrap gap-2">
					<Button type="button" variant="secondary" size="sm" onClick={() => setReloadNonce((n) => n + 1)}>
						Retry
					</Button>
					<Link href="/changes" className={buttonClass({ variant: "ghost", size: "sm" })}>
						Back to changes
					</Link>
				</div>
			</div>
		);
	}
	if (!change) {
		return (
			<div className="space-y-3">
				<ErrorBox message="Change not found" />
				<Link href="/changes" className={buttonClass({ variant: "ghost", size: "sm" })}>
					Back to changes
				</Link>
			</div>
		);
	}

	return (
		<div>
			{monitor ? (
				<div className="mb-4 flex items-center gap-3">
					<BrandLogo name={monitor.name} domain={monitor.url} brand={monitor.brand} size={36} />
					<div className="min-w-0 flex-1">
						<Link
							href={`/monitors/${monitor.id}`}
							className="text-lg font-bold text-[var(--fg)] hover:text-[var(--primary)]"
						>
							{monitor.name}
						</Link>
						<p className="text-xs text-[var(--ink-subtle)] font-mono truncate">{monitor.url}</p>
					</div>
				</div>
			) : null}

			<PageHeader
				title="Change detail"
				description={
					composeHeadline(parseSummaryParts(change.ai_summary), change.title) ||
					change.diff_summary ||
					"Content change"
				}
				actions={
					<>
						<Button
							type="button"
							variant="secondary"
							disabled={busy}
							onClick={toggleNoise}
						>
							{change.is_noise ? "Unmark noise" : "Mark as noise"}
						</Button>
						<Link href={`/monitors/${change.monitor_id}`} className={buttonClass({ variant: "ghost" })}>
							Back to monitor
						</Link>
					</>
				}
			/>
			{error ? <ErrorBox message={error} /> : null}

			<div className="mb-5 flex flex-wrap items-center gap-2">
				<CategoryBadge category={change.change_category} />
				{change.is_noise ? (
					<Badge tone="warn">noise</Badge>
				) : (
					<Badge tone="success">signal</Badge>
				)}
				{change.impact ? (
					<Badge
						tone={
							change.impact === "critical"
								? "danger"
								: change.impact === "high"
								? "warn"
								: change.impact === "medium"
								? "info"
								: "neutral"
						}
					>
						impact: {change.impact}
					</Badge>
				) : null}
				{change.confidence !== undefined && change.confidence !== null ? (
					<span className="inline-flex items-center rounded-full bg-[var(--surface-2)] border border-[var(--hairline)] px-2 py-0.5 text-[11px] font-medium text-[var(--ink)]">
						{Math.round(change.confidence <= 1 ? change.confidence * 100 : change.confidence)}% confidence
					</span>
				) : null}
			</div>

			{change.ai_summary ? (() => {
				const parts = parseSummaryParts(change.ai_summary);
				const body = parts.detail || change.diff_summary || "";
				return (
					<div className="mb-5 overflow-hidden rounded-[12px] border border-[var(--hairline)] bg-[var(--surface-1)] p-4">
						<div className="flex items-center justify-between gap-2 text-xs font-semibold uppercase tracking-wider text-[var(--primary)]">
							<div className="flex items-center gap-2">
								<svg className="h-4 w-4 text-[var(--primary)]" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
									<path d="M12 2l2.4 7.2L22 12l-7.6 2.8L12 22l-2.4-7.2L2 12l7.6-2.8L12 2z"/>
								</svg>
								<span>AI Change Summary</span>
							</div>
							{change.title ? (
								<span className="font-semibold text-[var(--fg)] normal-case tracking-normal">
									{change.title}
								</span>
							) : null}
						</div>
						{parts.reason ? (
							<p className="mt-2 text-xs font-medium text-[var(--warn)]">
								Held as noise: {parts.reason}
							</p>
						) : null}
						{body ? (
							<p className="mt-2 text-sm leading-relaxed font-medium text-[var(--fg)]">
								{body}
							</p>
						) : null}
					</div>
				);
			})() : null}

			{assistantError ? (
				<p className="mb-4 text-xs text-[var(--muted)]">{assistantError}</p>
			) : null}

			{workspaceId && aiSummariesEnabled && (monitor?.mode ?? change.mode) !== "visual" ? (
				<div className="mb-6">
					<DiffAiAssistant workspaceId={workspaceId} changeId={change.id} />
				</div>
			) : null}

			<div className="mb-4 grid gap-3 sm:grid-cols-2">
				<Card className="!p-4">
					<p className="section-label">Previous hash</p>
					<p className="mt-2 break-all font-mono text-xs text-[var(--ink)]">
						{change.previous_hash ?? "—"}
					</p>
					{prevSnap?.created_at ? (
						<p className="mt-1.5 text-[11px] text-[var(--ink-subtle)]">
							Captured {new Date(prevSnap.created_at).toLocaleString()}
						</p>
					) : null}
				</Card>
				<Card className="!p-4">
					<p className="section-label">New hash</p>
					<p className="mt-2 break-all font-mono text-xs text-[var(--ink)]">
						{change.new_hash}
					</p>
					{newSnap?.created_at ? (
						<p className="mt-1.5 text-[11px] text-[var(--ink-subtle)]">
							Captured {new Date(newSnap.created_at).toLocaleString()}
						</p>
					) : null}
				</Card>
			</div>

			{run ? (
				<div className="mb-6 flex flex-wrap items-center gap-2 text-xs text-[var(--ink-subtle)]">
					<Badge
						tone={
							run.status === "succeeded"
								? "success"
								: run.status === "failed"
									? "danger"
									: "neutral"
						}
					>
						run {run.status}
					</Badge>
					{run.http_status != null ? <span>HTTP {run.http_status}</span> : null}
					{run.latency_ms != null ? <span>· {run.latency_ms} ms</span> : null}
					{run.finished_at ? (
						<span>· {new Date(run.finished_at).toLocaleString()}</span>
					) : null}
				</div>
			) : null}

			{monitor?.mode === "visual" || change.mode === "visual" ? (
				<div className="mb-6 space-y-4">
					<SectionTitle>Visual comparison</SectionTitle>
					<VisualDiff
						before={
							(change.previous_run_id || prevSnap?.run_id)
								? screenshotUrl(
										`screenshots/${change.monitor_id}/${change.previous_run_id || prevSnap?.run_id}.png`,
										change.previous_screenshot_url || prevSnap?.raw_download_url,
									)
								: change.previous_screenshot_url || prevSnap?.raw_download_url
								? brandAssetUrl(change.previous_screenshot_url || prevSnap?.raw_download_url)
								: null
						}
						after={
							change.run_id
								? screenshotUrl(
										`screenshots/${change.monitor_id}/${change.run_id}.png`,
										change.screenshot_url || newSnap?.raw_download_url,
									)
								: change.screenshot_url || newSnap?.raw_download_url
								? brandAssetUrl(change.screenshot_url || newSnap?.raw_download_url)
								: null
						}
						beforeCaption={
							prevSnap?.created_at
								? new Date(prevSnap.created_at).toLocaleString()
								: null
						}
						afterCaption={
							newSnap?.created_at
								? new Date(newSnap.created_at).toLocaleString()
								: null
						}
						diffOverlay={
							change.diff_screenshot_url
								? change.run_id
									? screenshotUrl(
											`screenshots/${change.monitor_id}/${change.run_id}.diff.png`,
											change.diff_screenshot_url,
										)
									: screenshotUrl(null, change.diff_screenshot_url)
								: null
						}
					/>
					{change.diff ? (
						<details className="rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-1)] p-3 text-xs">
							<summary className="cursor-pointer font-medium text-[var(--ink-subtle)] hover:text-[var(--fg)]">
								Perceptual hash details
							</summary>
							<pre className="mt-2 font-mono text-[11px] text-[var(--ink)] whitespace-pre-wrap">
								{change.diff}
							</pre>
						</details>
					) : null}
				</div>
			) : (change.previous_text || change.new_text) ? (
				<div className="mb-6">
					<SectionTitle>Before / After</SectionTitle>
					<GithubDiff
						before={change.previous_text}
						after={change.new_text}
						unifiedDiff={change.diff}
						baseUrl={monitor?.url}
						stripBullets={isListDiff}
					/>
				</div>
			) : null}
		</div>
	);
}
