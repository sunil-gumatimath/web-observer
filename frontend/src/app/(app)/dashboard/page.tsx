"use client";

import Link from "next/link";
import { useEffect, useState, useSyncExternalStore } from "react";
import {
  Badge,
  Button,
  buttonClass,
  Card,
  EmptyState,
  ErrorBox,
  ModeBadge,
  PageHeader,
  SectionTitle,
  StatCard,
} from "@/components/ui";
import { SkeletonStats, SkeletonCard } from "@/components/skeleton";
import { ConfirmButton } from "@/components/confirm-dialog";
import { BrandLogo } from "@/components/brand-logo";
import { BrandCoverImage } from "@/components/brand-preview";
import { ActivityCard } from "@/components/activity-card";
import { OnboardingChecklist } from "@/components/onboarding-checklist";
import { api } from "@/lib/api";
import { brandHeroUrl, brandHostname, livePreviewUrl } from "@/lib/brand";
import { relativeTime } from "@/lib/format";
import type {
  AlertsSummary,
  Monitor,
  NotificationChannel,
  Usage,
} from "@/lib/types";
import {
  ImpactBadge,
  parseImpact,
} from "@/components/ui";
import { composeHeadline, parseSummaryParts } from "@/lib/summary";
import { ensureWorkspace } from "@/lib/workspace";
import { fetchCached, readCache, updateCached } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";
import { useAutoRefresh } from "@/lib/use-auto-refresh";

const CHANGE_COLORS: Record<string, string> = {
  pricing: "bg-emerald-500",
  availability: "bg-[var(--primary)]",
  legal: "bg-amber-500",
  content: "bg-purple-400",
  design: "bg-pink-400",
  api: "bg-indigo-400",
  security: "bg-[var(--danger)]",
  other: "bg-neutral-500",
};

function changeDotClass(cat: string | null): string {
  if (!cat) return "bg-neutral-600";
  return CHANGE_COLORS[cat] ?? "bg-neutral-500";
}

const DASHBOARD_VIEW_KEY = "web-observer:dashboard-view";
const DASHBOARD_VIEW_EVENT = "web-observer:dashboard-view";
type ViewMode = "grid" | "list";

function subscribeDashboardView(onStoreChange: () => void) {
  window.addEventListener("storage", onStoreChange);
  window.addEventListener(DASHBOARD_VIEW_EVENT, onStoreChange);
  return () => {
    window.removeEventListener("storage", onStoreChange);
    window.removeEventListener(DASHBOARD_VIEW_EVENT, onStoreChange);
  };
}

function getDashboardViewSnapshot(): ViewMode {
  try {
    return window.localStorage.getItem(DASHBOARD_VIEW_KEY) === "list" ? "list" : "grid";
  } catch {
    return "grid";
  }
}

function getDashboardViewServerSnapshot(): ViewMode {
  return "grid";
}

export default function DashboardPage() {
  usePageTitle("Overview");
  const initialWs = readCache<string>("activeWorkspaceId")?.data ?? "";
  const initialMonitors = initialWs
    ? readCache<Monitor[]>(cacheKeys.monitors(initialWs))
    : undefined;
  const initialUsage = initialWs
    ? readCache<Usage>(cacheKeys.usage(initialWs))
    : undefined;
  const initialAlerts = initialWs
    ? readCache<AlertsSummary | null>(cacheKeys.alertsSummary(initialWs))
    : undefined;
  const initialChannels = initialWs
    ? readCache<NotificationChannel[]>(cacheKeys.channels(initialWs))
    : undefined;
  const hasCachedDashboard = Boolean(initialWs && initialMonitors && initialUsage);

  const [monitors, setMonitors] = useState<Monitor[]>(initialMonitors?.data ?? []);
  const [usage, setUsage] = useState<Usage | null>(initialUsage?.data ?? null);
  const [alerts, setAlerts] = useState<AlertsSummary | null>(initialAlerts?.data ?? null);
  const [channels, setChannels] = useState<NotificationChannel[] | null>(
    initialChannels?.data ?? null,
  );
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(!hasCachedDashboard);
  const [workspaceId, setWorkspaceId] = useState<string>(initialWs);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(
    initialMonitors ? new Date(initialMonitors.updatedAt) : null,
  );
  const [baselineCaptured, setBaselineCaptured] = useState(false);
  const viewMode = useSyncExternalStore(
    subscribeDashboardView,
    getDashboardViewSnapshot,
    getDashboardViewServerSnapshot,
  );

  function switchViewMode(next: ViewMode) {
    try {
      window.localStorage.setItem(DASHBOARD_VIEW_KEY, next);
      window.dispatchEvent(new Event(DASHBOARD_VIEW_EVENT));
    } catch {
      /* storage unavailable */
    }
  }

  useEffect(() => {
    let cancelled = false;
    const force = refreshTick > 0;
    const opts = { force, maxAgeMs: force ? 0 : 4_000 };
    (async () => {
      try {
        const ws = await ensureWorkspace();
        // Warm default 14D change activity in parallel on initial load; subsequent
        // refreshes are driven by ActivityCard for whichever range is active.
        if (!force) {
          void fetchCached(
            cacheKeys.activity(ws, 14),
            () => api.getChangeActivity(ws, { days: 28 }),
            opts,
          ).catch(() => null);
        }

        const [m, u, a, c] = await Promise.all([
          fetchCached(cacheKeys.monitors(ws), () => api.listMonitors(ws), opts),
          fetchCached(cacheKeys.usage(ws), () => api.getUsage(ws), opts),
          fetchCached(
            cacheKeys.alertsSummary(ws),
            () => api.alertsSummary(ws),
            opts,
          ).catch(() => null),
          fetchCached(
            cacheKeys.channels(ws),
            () => api.listNotificationChannels(ws),
            opts,
          ).catch(() => null),
        ]);
        const hasChecksAlready =
          (u?.checks_count ?? 0) > 0 || m.some((item) => Boolean(item.latest_change));
        if (!cancelled) {
          setWorkspaceId(ws);
          setMonitors(m);
          setBaselineCaptured(hasChecksAlready);
          setUsage(u);
          setAlerts(a);
          setChannels((prev) => c ?? prev);
          setError(null);
          setLastUpdated(new Date());
          setLoading(false);
        }
        if (!hasChecksAlready && m[0]) {
          void api
            .listRuns(ws, m[0].id)
            .then((runs) => {
              if (!cancelled && runs.some((run) => run.status === "succeeded" && run.snapshot_id)) {
                setBaselineCaptured(true);
              }
            })
            .catch(() => {});
        }
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : "Failed to load dashboard");
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [refreshTick]);

  // 15s cadence plus an immediate refresh on tab focus/visibility; the old flat
  // 60s timer left a completed check invisible for up to a minute.
  useAutoRefresh(() => setRefreshTick((n) => n + 1));

  async function handlePauseAll() {
    if (!workspaceId || bulkBusy) return;
    setBulkBusy(true);
    setError(null);
    try {
      await api.pauseAllMonitors(workspaceId);
      updateCached<Monitor[]>(cacheKeys.monitors(workspaceId), (prev) =>
        prev.map((m) => ({ ...m, enabled: false })),
      );
      setMonitors((prev) => prev.map((m) => ({ ...m, enabled: false })));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to pause monitors");
    } finally {
      setBulkBusy(false);
    }
  }

  async function handleResumeAll() {
    if (!workspaceId || bulkBusy) return;
    setBulkBusy(true);
    setError(null);
    try {
      await api.resumeAllMonitors(workspaceId);
      updateCached<Monitor[]>(cacheKeys.monitors(workspaceId), (prev) =>
        prev.map((m) => ({ ...m, enabled: true })),
      );
      setMonitors((prev) => prev.map((m) => ({ ...m, enabled: true })));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to resume monitors");
    } finally {
      setBulkBusy(false);
    }
  }

  if (loading)
    return (
      <div suppressHydrationWarning className="space-y-4">
        <SkeletonStats />
        <div suppressHydrationWarning className="space-y-2">
          {Array.from({ length: 4 }).map((_, i) => (
            <SkeletonCard key={i} />
          ))}
        </div>
      </div>
    );

  const active = monitors.filter((m) => m.enabled).length;
  const checksPct =
    usage?.checks_limit && usage.checks_limit > 0
      ? (100 * (usage.checks_count ?? 0)) / usage.checks_limit
      : null;
  const monitorsPct =
    usage?.max_monitors && usage.max_monitors > 0
      ? (100 * monitors.length) / usage.max_monitors
      : null;
  const hasMonitor = monitors.length > 0;
  const hasBaseline =
    baselineCaptured ||
    (usage?.checks_count ?? 0) > 0 ||
    monitors.some((m) => Boolean(m.latest_change));
  const recentMonitors = [...monitors]
    .sort((a, b) => {
      const timeA = new Date(a.latest_change?.created_at || a.created_at).getTime();
      const timeB = new Date(b.latest_change?.created_at || b.created_at).getTime();
      return timeB - timeA;
    })
    .slice(0, 8);
  const hasChannel = channels === null || channels.some((c) => c.enabled);
  const showChecklist = !hasMonitor || !hasBaseline || !hasChannel;

  return (
    <div>
      <PageHeader
        title="Overview"
        description="Workspace health, usage for today, and your latest monitors."
        actions={
          <>
            {lastUpdated ? (
              <span
                className="self-center text-xs text-[var(--muted)]"
                title={lastUpdated.toLocaleString()}
              >
                Updated {relativeTime(lastUpdated.toISOString())}
              </span>
            ) : null}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => setRefreshTick((n) => n + 1)}
            >
              Refresh
            </Button>
            <ConfirmButton
              title="Pause all monitors?"
              body={`This pauses ${active} active monitor${active === 1 ? "" : "s"}. Scheduled checks stop until you resume them.`}
              confirmLabel="Pause all"
              variant="secondary"
              busy={bulkBusy}
              disabled={active === 0}
              onConfirm={handlePauseAll}
            >
              Pause all
            </ConfirmButton>
            {monitors.length > 0 && active < monitors.length ? (
              <Button type="button" variant="secondary" disabled={bulkBusy} onClick={handleResumeAll}>
                Resume all
              </Button>
            ) : null}
            <Link
              href="/monitors/new"
              className={buttonClass({ variant: "primary" })}
            >
              <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2} aria-hidden="true">
                <path strokeLinecap="round" strokeLinejoin="round" d="M12 4.5v15m7.5-7.5h-15" />
              </svg>
              New monitor
            </Link>
          </>
        }
      />
      {error ? <ErrorBox message={error} /> : null}

      <div className="mb-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <StatCard
          label="Monitors"
          value={monitors.length}
          hint={`${active} active · limit ${usage?.max_monitors ?? "—"}`}
          progress={monitorsPct}
        />
        <StatCard
          label="Unread alerts"
          value={alerts?.unread ?? 0}
          hint={
            alerts
              ? `${alerts.total} total · ${alerts.noise} noise`
              : "Open inbox"
          }
        />
        <StatCard
          label="Checks today"
          value={usage?.checks_count ?? 0}
          hint={`of ${usage?.checks_limit ?? "—"} allowed`}
          progress={checksPct}
        />
        <StatCard
          label="Notifications today"
          value={usage?.notifications_count ?? 0}
          hint="Change alerts sent"
        />
      </div>

      <ActivityCard workspaceId={workspaceId} monitors={monitors} refreshKey={refreshTick} />

      {showChecklist ? (
        <OnboardingChecklist
          hasMonitor={hasMonitor}
          hasBaseline={hasBaseline}
          hasChannel={hasChannel}
          firstMonitorId={monitors[0]?.id ?? null}
        />
      ) : null}

      <SectionTitle
        action={
          monitors.length > 0 ? (
            <div className="flex items-center gap-3">
              <div
                role="group"
                aria-label="View mode"
                className="inline-flex rounded-full border border-[var(--hairline)] bg-[var(--surface-1)] p-0.5"
              >
                <button
                  type="button"
                  onClick={() => switchViewMode("grid")}
                  aria-pressed={viewMode === "grid"}
                  aria-label="Grid view"
                  className={`flex h-6 items-center justify-center rounded-full px-2.5 text-[11px] font-medium transition ${
                    viewMode === "grid"
                      ? "bg-[var(--primary)] text-[var(--on-primary)]"
                      : "text-[var(--ink-subtle)] hover:text-[var(--ink)]"
                  }`}
                >
                  Grid
                </button>
                <button
                  type="button"
                  onClick={() => switchViewMode("list")}
                  aria-pressed={viewMode === "list"}
                  aria-label="List view"
                  className={`flex h-6 items-center justify-center rounded-full px-2.5 text-[11px] font-medium transition ${
                    viewMode === "list"
                      ? "bg-[var(--primary)] text-[var(--on-primary)]"
                      : "text-[var(--ink-subtle)] hover:text-[var(--ink)]"
                  }`}
                >
                  List
                </button>
              </div>
              <Link href="/monitors" className="text-xs font-medium text-[var(--primary)] hover:opacity-80">
                View all →
              </Link>
            </div>
          ) : null
        }
      >
        Recent monitors
      </SectionTitle>

      {monitors.length === 0 ? (
        error ? null : (
        <EmptyState
          title="No monitors yet"
          body="Create a monitor for a public URL — page content, site links, product price, list items, JSON field, RSS feed, GitHub README, visual diff, or security scan."
          action={
            <Link
              href="/monitors/new"
              className={buttonClass({ variant: "primary" })}
            >
              Create your first monitor
            </Link>
          }
        />
        )
      ) : viewMode === "grid" ? (
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {recentMonitors.map((m) => {
            const coverSources = [brandHeroUrl(m.brand), livePreviewUrl(m.brand)];
            const host = brandHostname(m.url);
            const summaryText = m.latest_change
              ? composeHeadline(
                  parseSummaryParts(m.latest_change.ai_summary),
                  m.latest_change.title,
                ) ||
                m.latest_change.diff_summary ||
                "Content changed"
              : m.brand?.description || "Watching — no changes yet";
            return (
              <Link
                key={m.id}
                href={`/monitors/${m.id}`}
                className="group flex h-full flex-col overflow-hidden rounded-2xl border border-[var(--hairline)] bg-[var(--surface-1)] transition hover:-translate-y-0.5 hover:border-[var(--hairline-strong)]"
              >
                <div className="relative h-28 overflow-hidden bg-[var(--surface-2)]">
                  <BrandCoverImage
                    sources={coverSources}
                    alt={`${m.name} preview`}
                    title={m.brand?.title || m.name}
                    hostname={host}
                    compact
                    imageClassName="transition duration-500 group-hover:scale-[1.02]"
                  />
                  {m.latest_change && !m.latest_change.is_read ? (
                    <span className="absolute right-2.5 top-2.5 z-10 inline-flex items-center rounded-full bg-[var(--primary)] px-2 py-0.5 text-[10px] font-semibold text-[var(--on-primary)] shadow-sm">
                      new
                    </span>
                  ) : null}
                </div>
                <div className="relative z-10 flex flex-1 flex-col px-4 pb-4">
                  <div className="-mt-7 flex size-12 items-center justify-center overflow-hidden rounded-xl border border-[var(--hairline)] bg-[var(--surface-1)] p-1 shadow-sm">
                    <BrandLogo brand={m.brand} name={m.name} domain={m.url} size={36} />
                  </div>
                  <div className="mt-2.5 min-w-0">
                    <div className="flex items-center gap-2">
                      <p className="truncate text-sm font-semibold text-[var(--fg)]">
                        {m.brand?.title || m.name}
                      </p>
                      {m.latest_change?.change_category ? (
                        <span
                          className={`h-2 w-2 shrink-0 rounded-full ${changeDotClass(m.latest_change.change_category)}`}
                          aria-hidden
                        />
                      ) : null}
                    </div>
                    <p className="mt-0.5 truncate font-mono text-[11px] text-[var(--ink-subtle)]">
                      {host || m.url}
                    </p>
                  </div>
                  <p className="mt-2.5 line-clamp-2 min-h-[2.25rem] text-xs leading-relaxed text-[var(--ink-muted)]">
                    {summaryText}
                  </p>
                  <div className="mt-3 flex items-center justify-between gap-2 border-t border-[var(--hairline)] pt-2.5">
                    <div className="flex items-center gap-1.5">
                      <ModeBadge mode={m.mode} />
                      <Badge tone={m.enabled ? "success" : "warn"}>
                        {m.enabled ? "active" : "paused"}
                      </Badge>
                    </div>
                    <span className="text-[11px] text-[var(--ink-tertiary)]">
                      {m.latest_change ? relativeTime(m.latest_change.created_at) : "watching"}
                    </span>
                  </div>
                </div>
              </Link>
            );
          })}
        </div>
      ) : (
        <div className="space-y-2">
          {recentMonitors.map((m) => (
            <Link key={m.id} href={`/monitors/${m.id}`} className="block">
              <Card hover className="flex items-center justify-between gap-4 !py-4">
                <div className="flex min-w-0 items-start gap-3">
                  <BrandLogo brand={m.brand} name={m.name} domain={m.url} size={28} className="mt-0.5" />
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <p className="truncate font-medium text-[var(--fg)]">{m.name}</p>
                      {m.latest_change && !m.latest_change.is_read ? <Badge tone="info">new</Badge> : null}
                      {m.latest_change?.change_category ? (
                        <span className={`h-2 w-2 rounded-full ${changeDotClass(m.latest_change.change_category)}`} aria-hidden />
                      ) : null}
                      {m.latest_change?.ai_summary ? (
                        <ImpactBadge
                          impact={m.latest_change.impact ?? parseImpact(m.latest_change.ai_summary)}
                        />
                      ) : null}
                    </div>
                    <p className="truncate text-xs text-[var(--ink-subtle)]">{m.url}</p>
                    <p className="mt-1 truncate text-sm text-[var(--ink-muted)]">
                      {m.latest_change
                        ? composeHeadline(
                            parseSummaryParts(m.latest_change.ai_summary),
                            m.latest_change.title,
                          ) ||
                          m.latest_change.diff_summary ||
                          "Content changed"
                        : "Watching — no changes yet"}
                    </p>
                    {m.latest_change ? (
                      <p className="mt-0.5 text-[11px] text-[var(--ink-tertiary)]">
                        {relativeTime(m.latest_change.created_at)}
                        {m.latest_change.is_noise ? " · noise" : ""}
                      </p>
                    ) : null}
                  </div>
                </div>
                <div className="flex shrink-0 flex-wrap items-center justify-end gap-2">
                  <ModeBadge mode={m.mode} />
                  <Badge tone={m.enabled ? "success" : "warn"}>
                    {m.enabled ? "active" : "paused"}
                  </Badge>
                </div>
              </Card>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}
