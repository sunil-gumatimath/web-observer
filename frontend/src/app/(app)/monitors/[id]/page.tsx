"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import {
	Badge,
	Button,
	buttonClass,
	Card,
	CategoryBadge,
	ErrorBox,
	ImpactBadge,
	ModeBadge,
	parseImpact,
	SectionTitle,
	Select,
	Spinner,
} from "@/components/ui";
import { ConfirmButton } from "@/components/confirm-dialog";
import { BrandLogo } from "@/components/brand-logo";
import { BrandCoverImage, ExpandableDescription } from "@/components/brand-preview";
import { SkeletonHero } from "@/components/skeleton";
import {
	brandHeroUrl,
	brandHostname,
	hasBrandData,
	isLivePreviewStale,
	livePreviewUrl,
	needsBrandRefresh,
} from "@/lib/brand";
import { relativeTime } from "@/lib/format";
import { api, ApiError, screenshotUrl } from "@/lib/api";
import { copyToClipboard } from "@/lib/use-copy-feedback";
import { VALUE_HISTORY_MODES } from "@/lib/modes";
import {
  isActiveRun,
  runsSignature,
  TERMINAL_RUN_STATUSES as TERMINAL,
} from "@/lib/monitor-runs";
import type {
	ChangeEvent,
	Monitor,
	MonitorRun,
	ShareLinkRow,
	SnapshotAccess,
	ValuePoint,
} from "@/lib/types";
import { ValueChart } from "@/components/value-chart";
import { ensureWorkspace } from "@/lib/workspace";
import { invalidateCachePrefix } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { usePageTitle } from "@/lib/use-page-title";
import { CapturedContentPreview } from "@/components/captured-content-preview";
import { composeHeadline, parseSummaryParts, stripDecoration } from "@/lib/summary";

const VisualDiff = dynamic(
	() => import("@/components/visual-diff").then((m) => m.VisualDiff),
	{ ssr: false },
);

// Polling budget: the first check can legitimately take a while (cold backend,
// large pages, browser queue — backend workers allow 120-180s), so the budget
// only expires after this long with *no observed progress* (no new run and no
// status change). Any progress restarts the clock. After expiry the UI says so
// but keeps a slow background watch: a late finish still settles the card
// without a manual refresh.
const POLL_MS = 1500;
// Idle safety net. With no check in flight we still poll — slowly — so a run
// the *scheduler* starts, or one triggered from another tab, shows up without a
// manual reload.
const IDLE_POLL_MS = 15_000;
const POLL_SLOW_MS = 15_000;
const POLL_MAX_MS = 45_000;
// SSE reconnect backoff, and how long the stream may stay silent before the
// fallback poller stops trusting it. The server heartbeats every 15s, so three
// missed beats means the connection is half-open or proxy-buffered.
const SSE_RETRY_MS = 2_000;
const SSE_RETRY_MAX_MS = 30_000;
const SSE_STALL_MS = 45_000;
// Live preview capture runs on the browser worker (Chromium launch + page
// load, up to ~30s), so poll the monitor for the new screenshot.
const PREVIEW_POLL_MS = 3_000;
const PREVIEW_POLL_MAX_TRIES = 12;
// A just-created monitor has brand enrichment in flight on a worker; wait for
// it (instead of racing it) before discovering the brand ourselves.
const BRAND_ENRICH_GRACE_MS = 2 * 60 * 1000;
const BRAND_POLL_MS = 3_000;
const BRAND_POLL_MAX_TRIES = 10;

export default function MonitorDetailPage() {
	return (
		<Suspense fallback={<Spinner />}>
			<MonitorDetailKeyed />
		</Suspense>
	);
}

function MonitorDetailKeyed() {
	const params = useParams<{ id: string }>();
	return <MonitorDetailInner key={params.id} monitorId={params.id} />;
}

function MonitorDetailInner({ monitorId }: { monitorId: string }) {
	const router = useRouter();
	const searchParams = useSearchParams();
	const isFresh = searchParams.get("fresh") === "1";

	const [workspaceId, setWorkspaceId] = useState<string | null>(null);
	const [monitor, setMonitor] = useState<Monitor | null>(null);
	usePageTitle(monitor ? monitor.name : "Monitor detail");
	const [runs, setRuns] = useState<MonitorRun[]>([]);
	const [changes, setChanges] = useState<ChangeEvent[]>([]);
	const [valuePoints, setValuePoints] = useState<ValuePoint[]>([]);
	const [error, setError] = useState<string | null>(null);
	const [busy, setBusy] = useState(false);
	const [loading, setLoading] = useState(true);

	const [shareOpen, setShareOpen] = useState(false);
	const [shareLinks, setShareLinks] = useState<ShareLinkRow[]>([]);
	const [shareLinksLoading, setShareLinksLoading] = useState(false);
	const [shareError, setShareError] = useState<string | null>(null);
	const [shareExpiresDays, setShareExpiresDays] = useState("");
	const [shareUrl, setShareUrl] = useState<string | null>(null);
	const [shareBusy, setShareBusy] = useState(false);
	const [revokingLinkId, setRevokingLinkId] = useState<string | null>(null);
	const [shareMsg, setShareMsg] = useState<string | null>(null);
	const [shareNowMs, setShareNowMs] = useState<number>(() => Date.now());
	const [canRevokeShareLinks, setCanRevokeShareLinks] = useState<boolean>(false);
	const [canCreateShareLinks, setCanCreateShareLinks] = useState<boolean>(false);
	const [currentUserId, setCurrentUserId] = useState<string | null>(null);

	const [pollSlow, setPollSlow] = useState(false);
	const [pollTimedOut, setPollTimedOut] = useState(false);
	const [previewSnapshot, setPreviewSnapshot] = useState<SnapshotAccess | null>(null);
	const [previewLoading, setPreviewLoading] = useState(false);
	const [showFreshBanner, setShowFreshBanner] = useState(isFresh);
	const [brandRefreshing, setBrandRefreshing] = useState(false);
	const [previewCapturing, setPreviewCapturing] = useState(false);
	const [sseConnected, setSseConnected] = useState(false);
	const [heroFailed, setHeroFailed] = useState(false);
	const [heroErrorUrl, setHeroErrorUrl] = useState<string | null>(null);
	const [screenshotFailed, setScreenshotFailed] = useState(false);
	// Brand preview (og:image) is the default when it works; live web preview is the fallback/toggle.
	const [showBrandImage, setShowBrandImage] = useState(true);

	const pollStartedAt = useRef<number | null>(null);
	// Fingerprint of the last observed run list: any new run or status change
	// counts as progress and restarts the stall budget (see polling effect).
	const lastRunsSig = useRef<string | null>(null);
	// True once SSE has delivered an event on the current connection; the
	// fallback interval idles while the stream is live. Ref (not state) so the
	// stream connecting doesn't tear down and restart the effect.
	const sseLiveRef = useRef(false);
	// When the stream last produced any frame, heartbeats included. Lets the
	// poller notice a half-open or proxy-buffered connection and take over.
	const lastSseAt = useRef(0);
	// Latest `shouldPoll` for callbacks that must not re-create the stream.
	const shouldPollRef = useRef(false);
	// Latest values for the polling interval callback to read without being in
	// the effect deps (prevents the interval from being torn down every poll).
	const isFreshRef = useRef(isFresh);
	const monitorIdRef = useRef(monitorId);
	useEffect(() => {
		isFreshRef.current = isFresh;
		monitorIdRef.current = monitorId;
	}, [isFresh, monitorId]);

	// Reset the image-failure flags when the monitor's hero image changes.
	// Derived during render (React's supported "adjust state during render"
	// pattern) instead of in an effect, so no cascading render is scheduled.
	const heroKey = `${monitor?.id ?? ""}|${monitor?.brand?.hero_path ?? ""}|${monitor?.brand?.hero_url ?? ""}|${monitor?.brand?.preview_path ?? ""}|${monitor?.brand?.preview_at ?? ""}`;
	const [lastHeroKey, setLastHeroKey] = useState(heroKey);
	if (lastHeroKey !== heroKey) {
		setLastHeroKey(heroKey);
		setHeroFailed(false);
		setHeroErrorUrl(null);
		setScreenshotFailed(false);
	}

	const loadSeqRef = useRef(0);

	const load = useCallback(async () => {
		const seq = ++loadSeqRef.current;
		const ws = await ensureWorkspace();
		if (seq !== loadSeqRef.current) return { ws, runs: [] as MonitorRun[] };
		setWorkspaceId(ws);
		const [m, r, c] = await Promise.all([
			api.getMonitor(ws, monitorId),
			api.listRuns(ws, monitorId),
			api.listChanges(ws, monitorId),
		]);
		if (seq !== loadSeqRef.current) return { ws, runs: r };
		setMonitor(m);
		setRuns(r);
		setChanges(c);
		if (VALUE_HISTORY_MODES.includes(m.mode)) {
			try {
				const h = await api.getValueHistory(ws, monitorId);
				if (seq === loadSeqRef.current) setValuePoints(h.points);
			} catch {
				// History is a bonus panel — never fail the page for it.
			}
		}
		return { ws, runs: r };
	}, [monitorId]);

	const shareRequestSeq = useRef(0);

	useEffect(() => {
		if (!workspaceId || !monitorId) return;
		let cancelled = false;
		const seq = ++shareRequestSeq.current;
		api.listShareLinks(workspaceId, monitorId)
			.then((rows) => {
				if (!cancelled && seq === shareRequestSeq.current) {
					setShareNowMs(Date.now());
					setShareLinks(rows);
				}
			})
			.catch(() => {
				// Silent initial prefetch; explicit panel open surfaces any error.
			});
		if (typeof api.me === "function" && typeof api.listMembers === "function") {
			Promise.all([api.me(), api.listMembers(workspaceId)])
				.then(([me, members]) => {
					if (cancelled) return;
					setCurrentUserId(me?.id ?? null);
					if (me?.is_internal) {
						setCanRevokeShareLinks(true);
						setCanCreateShareLinks(true);
						return;
					}
					const wsRole = Array.isArray(members)
						? members.find((m) => m.user_id === me?.id)?.role
						: undefined;
					const isAdmin = wsRole === "owner" || wsRole === "admin";
					setCanRevokeShareLinks(isAdmin);
					setCanCreateShareLinks(isAdmin);
				})
				.catch(() => {
					if (cancelled) return;
					setCanRevokeShareLinks(false);
					setCanCreateShareLinks(false);
				});
		}
		return () => {
			cancelled = true;
		};
	}, [workspaceId, monitorId]);

	useEffect(() => {
		let nextExpiryMs: number | null = null;
		for (const link of shareLinks) {
			if (!link.enabled || !link.expires_at) continue;
			const ms = Date.parse(link.expires_at);
			if (!Number.isFinite(ms) || ms <= shareNowMs) continue;
			if (nextExpiryMs === null || ms < nextExpiryMs) {
				nextExpiryMs = ms;
			}
		}
		if (nextExpiryMs === null) return;
		const delay = Math.min(Math.max(100, nextExpiryMs - shareNowMs + 50), 2_147_483_647);
		const timer = setTimeout(() => {
			setShareNowMs(Date.now());
		}, delay);
		return () => clearTimeout(timer);
	}, [shareLinks, shareNowMs]);

	useEffect(() => {
		let cancelled = false;
		(async () => {
			try {
				await load();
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
	}, [load]);

	// Live page preview: the capture runs on the browser worker, so after
	// queueing one we poll the monitor until `brand.preview_at` changes (or
	// give up: bot-walled pages never produce a preview and keep the logo/hero).
	const mountedRef = useRef(true);
	useEffect(() => {
		mountedRef.current = true;
		return () => {
			mountedRef.current = false;
		};
	}, []);

	const loadShareLinks = useCallback(async (ws: string, id: string) => {
		const seq = ++shareRequestSeq.current;
		setShareLinksLoading(true);
		setShareError(null);
		try {
			const rows = await api.listShareLinks(ws, id);
			if (
				mountedRef.current &&
				monitorIdRef.current === id &&
				seq === shareRequestSeq.current
			) {
				setShareNowMs(Date.now());
				setShareLinks(rows);
			}
		} catch (e) {
			if (
				mountedRef.current &&
				monitorIdRef.current === id &&
				seq === shareRequestSeq.current
			) {
				setShareError(e instanceof Error ? e.message : "Failed to load share links");
			}
		} finally {
			if (
				mountedRef.current &&
				monitorIdRef.current === id &&
				seq === shareRequestSeq.current
			) {
				setShareLinksLoading(false);
			}
		}
	}, []);

	const waitForLivePreview = useCallback(
		async (ws: string, baselineAt: string | null, opts?: { silent?: boolean }) => {
			const targetId = monitorIdRef.current;
			if (!opts?.silent) setPreviewCapturing(true);
			try {
				for (let i = 0; i < PREVIEW_POLL_MAX_TRIES; i++) {
					await new Promise((resolve) => setTimeout(resolve, PREVIEW_POLL_MS));
					if (!mountedRef.current || monitorIdRef.current !== targetId) return;
					const latest = await api.getMonitor(ws, targetId);
					if (!mountedRef.current || monitorIdRef.current !== targetId) return;
					if ((latest.brand?.preview_at ?? null) !== baselineAt) {
						setScreenshotFailed(false);
						setMonitor(latest);
						return;
					}
				}
			} catch {
				// Preview is cosmetic: stop quietly on network errors.
			} finally {
				if (mountedRef.current && monitorIdRef.current === targetId && !opts?.silent) {
					setPreviewCapturing(false);
				}
			}
		},
		[],
	);

	// Brand discovery must work for every monitor, not just ones whose
	// enrichment happened to succeed at creation time. Each effect runs at most
	// once per monitor (ref guards) so polling/refresh can't retrigger it.
	const autoBrandFor = useRef<string | null>(null);
	const autoPreviewFor = useRef<string | null>(null);

	// 1) No brand data yet, or stale/broken legacy brand fields. A just-created
	// monitor has enrichment in flight on a worker, so wait for it; an older
	// monitor (created before brand support, or with broken/stale brand fields)
	// is discovered/refreshed immediately.
	useEffect(() => {
		if (loading || !workspaceId || !monitor) return;
		if (!needsBrandRefresh(monitor.brand, monitor.mode)) return;
		if (autoBrandFor.current === monitor.id) return;
		autoBrandFor.current = monitor.id;
		const ws = workspaceId;
		const id = monitor.id;
		const hasAnyBrand = hasBrandData(monitor.brand);
		const justCreated =
			!hasAnyBrand && Date.now() - Date.parse(monitor.created_at) < BRAND_ENRICH_GRACE_MS;
		void (async () => {
			try {
				let latest: Monitor | null = null;
				if (justCreated) {
					for (let i = 0; i < BRAND_POLL_MAX_TRIES; i++) {
						await new Promise((resolve) => setTimeout(resolve, BRAND_POLL_MS));
						if (!mountedRef.current || monitorIdRef.current !== id) return;
						const next = await api.getMonitor(ws, id);
						if (!mountedRef.current || monitorIdRef.current !== id) return;
						if (hasBrandData(next.brand)) {
							latest = next;
							break;
						}
					}
				}
				if (latest && !needsBrandRefresh(latest.brand, latest.mode)) {
					setMonitor(latest);
					if (latest.mode !== "json_field" && isLivePreviewStale(latest.brand)) {
						const hasVisual = Boolean(brandHeroUrl(latest.brand) || livePreviewUrl(latest.brand));
						autoPreviewFor.current = id;
						await waitForLivePreview(ws, latest.brand?.preview_at ?? null, {
							silent: hasVisual,
						});
					}
					return;
				}
				// Nothing arrived (or the monitor has stale/broken brand data): discover it now.
				const updated = await api.enrichBrand(ws, id);
				if (!mountedRef.current || monitorIdRef.current !== id) return;
				setMonitor(updated);
				if (updated.mode !== "json_field" && isLivePreviewStale(updated.brand)) {
					const hasVisual = Boolean(brandHeroUrl(updated.brand) || livePreviewUrl(updated.brand));
					autoPreviewFor.current = id;
					await waitForLivePreview(ws, updated.brand?.preview_at ?? null, {
						silent: hasVisual,
					});
				}
			} catch {
				// Brand is cosmetic; the brand card / favicon fallback stays.
			}
		})();
	}, [loading, workspaceId, monitor, waitForLivePreview]);

	// 2) Ensure every non-API monitor has a fresh live web preview screenshot
	// (primary WebDog-style cover banner, with og:image as fallback/toggle).
	useEffect(() => {
		if (loading || !workspaceId || !monitor) return;
		if (monitor.mode === "json_field") return;
		if (autoPreviewFor.current === monitor.id) return;
		if (!hasBrandData(monitor.brand)) return;
		if (!isLivePreviewStale(monitor.brand)) return;
		const upstream = monitor.brand?.hero_url || null;
		const hasHero =
			Boolean(brandHeroUrl(monitor.brand)) &&
			!(heroFailed && (!upstream || upstream === heroErrorUrl));
		const hasShot = Boolean(livePreviewUrl(monitor.brand)) && !screenshotFailed;
		autoPreviewFor.current = monitor.id;
		const ws = workspaceId;
		const id = monitor.id;
		const baseline = monitor.brand?.preview_at ?? null;
		void (async () => {
			try {
				const res = await api.refreshLivePreview(ws, id);
				if (res.queued && mountedRef.current && monitorIdRef.current === id) {
					await waitForLivePreview(ws, baseline, { silent: hasHero || hasShot });
				}
			} catch {
				// Optional enrichment; the brand card stays.
			}
		})();
	}, [loading, workspaceId, monitor, heroFailed, heroErrorUrl, screenshotFailed, waitForLivePreview]);

	// Live updates: SSE primary with polling fallback.
	// `polling` stays true while waiting (even past the stall budget) so the
	// result card keeps its spinner; `pollTimedOut` only switches the card to
	// the "taking too long" advisory while a slow background watch continues.
	const hasActiveRun = runs.some(isActiveRun);
	const waitingForFirst =
		showFreshBanner &&
		(runs.length === 0 || runs.every((r) => !TERMINAL.has(r.status)));
	const shouldPoll =
		!loading && !!workspaceId && (hasActiveRun || waitingForFirst);
	const polling = shouldPoll;
	// The slow/stalled advisories only mean something while a wait is in
	// flight. Deriving them from `shouldPoll` lets them clear themselves the
	// instant the wait ends, with no setState in an effect body.
	const showPollSlow = pollSlow && polling;
	const showPollTimedOut = pollTimedOut && polling;

	useEffect(() => {
		shouldPollRef.current = shouldPoll;
	}, [shouldPoll]);

	// Any new run or status change restarts the stall budget. Without this a
	// healthy-but-slow first check (cold backend, large page, browser queue)
	// outlives the fixed budget and the UI dead-ends while the worker is still
	// going — recoverable only by a manual refresh.
	const noteProgress = useCallback((next: MonitorRun[]) => {
		const sig = runsSignature(next);
		if (sig === lastRunsSig.current) return;
		lastRunsSig.current = sig;
		pollStartedAt.current = Date.now();
		setPollSlow(false);
		setPollTimedOut(false);
	}, []);

	// One refresh path shared by the SSE stream and the fallback poller.
	const refresh = useCallback(async () => {
		const { ws, runs: next } = await load();
		noteProgress(next);

		const stillActive = next.some(isActiveRun);
		const hasTerminal = next.some((r) => TERMINAL.has(r.status));

		if (!stillActive && hasTerminal) {
			if (ws) {
				invalidateCachePrefix(`activity:${ws}:`);
				invalidateCachePrefix(`alerts:${ws}:`);
				invalidateCachePrefix(cacheKeys.alertsSummary(ws));
				invalidateCachePrefix(cacheKeys.monitors(ws));
			}
			// Settled. Clear the wait budget but KEEP the stream open: a
			// scheduled run can start at any moment and must appear without a
			// reload. This used to abort the connection for good.
			pollStartedAt.current = null;
			lastRunsSig.current = null;
			setPollSlow(false);
			setPollTimedOut(false);
			if (isFreshRef.current) {
				// Guard against concurrent refreshes both firing a replace.
				isFreshRef.current = false;
				router.replace(`/monitors/${monitorIdRef.current}`, { scroll: false });
			}
			return;
		}

		const started = pollStartedAt.current;
		if (shouldPollRef.current && started != null) {
			const waited = Date.now() - started;
			if (waited > POLL_SLOW_MS) setPollSlow(true);
			if (waited > POLL_MAX_MS) setPollTimedOut(true);
		}
	}, [load, noteProgress, router]);

	// Arm/clear the stall budget as waits begin and end. Refs only — the
	// advisory flags are derived from `shouldPoll`, so this effect never calls
	// setState (which would cascade an extra render on every transition).
	useEffect(() => {
		if (!shouldPoll) {
			pollStartedAt.current = null;
			lastRunsSig.current = null;
			return;
		}
		if (pollStartedAt.current == null) pollStartedAt.current = Date.now();
	}, [shouldPoll]);

	// SSE stream. Deliberately NOT gated on `shouldPoll`: that flag is derived
	// from the runs loaded once at mount, so a run the scheduler starts later
	// (or one triggered from another tab) left this page permanently stale
	// until a manual reload. The stream now lives as long as the page is
	// mounted and reconnects with backoff when the server ends it.
	useEffect(() => {
		if (loading || !workspaceId) return;
		const ac = new AbortController();
		let stopped = false;
		let retryTimer: number | null = null;
		let backoff = SSE_RETRY_MS;

		async function connect() {
			if (stopped) return;
			try {
				await api.streamMonitorEvents(
					workspaceId!,
					monitorId,
					(event) => {
						lastSseAt.current = Date.now();
						if (event === "connected") {
							sseLiveRef.current = true;
							backoff = SSE_RETRY_MS;
							setSseConnected(true);
							return;
						}
						if (event === "ping") {
							sseLiveRef.current = true;
							return; // heartbeat: liveness only
						}
						if (event === "run" || event === "change") {
							sseLiveRef.current = true;
							backoff = SSE_RETRY_MS; // healthy stream: reset backoff
							void refresh().catch(() => {
								/* next frame or poll tick retries */
							});
						}
						// "done"/"error": the server closed the stream. Fall
						// through and reconnect instead of going dark.
					},
					ac.signal,
				);
			} catch (err) {
				if (err instanceof ApiError && (err.status === 401 || err.status === 403 || err.status === 404)) {
					setSseConnected(false);
					sseLiveRef.current = false;
					return;
				}
				/* aborted or transport error — reconnect logic below */
			}
			if (stopped || ac.signal.aborted) return;

			setSseConnected(false);
			sseLiveRef.current = false;
			retryTimer = window.setTimeout(connect, backoff);
			backoff = Math.min(backoff * 2, SSE_RETRY_MAX_MS);
		}

		sseLiveRef.current = false;
		void connect();

		return () => {
			stopped = true;
			if (retryTimer != null) window.clearTimeout(retryTimer);
			ac.abort();
			sseLiveRef.current = false;
			setSseConnected(false);
		};
	}, [loading, workspaceId, monitorId, refresh]);

	// Fallback poller. Always armed while mounted: fast while a check is in
	// flight, slow when idle, and silent whenever the stream is actually
	// delivering. A stream that has gone quiet for SSE_STALL_MS is treated as
	// dead (half-open TCP, buffering proxy) so polling takes over.
	useEffect(() => {
		if (loading || !workspaceId) return;
		const period = shouldPoll ? POLL_MS : IDLE_POLL_MS;
		let pollInFlight = false;
		const id = window.setInterval(() => {
			const streamTrusted =
				sseLiveRef.current && Date.now() - lastSseAt.current < SSE_STALL_MS;
			if (streamTrusted || pollInFlight) return;
			pollInFlight = true;
			void refresh()
				.catch(() => {
					/* keep polling */
				})
				.finally(() => {
					pollInFlight = false;
				});
		}, period);
		return () => window.clearInterval(id);
	}, [loading, workspaceId, shouldPoll, refresh]);

	// Load snapshot preview for latest successful run.
	const latestOkSnapId = runs.find(
		(r) => r.status === "succeeded" && r.snapshot_id,
	)?.snapshot_id ?? null;

	useEffect(() => {
		if (!workspaceId || !latestOkSnapId) {
			// Defer the reset so the effect body has no synchronous state updates.
			queueMicrotask(() => {
				setPreviewSnapshot(null);
				setPreviewLoading(false);
			});
			return;
		}

		let active = true;
		queueMicrotask(() => {
			if (active) setPreviewLoading(true);
		});

		api.getSnapshot(workspaceId, latestOkSnapId)
			.then((snap) => {
				if (active) {
					setPreviewSnapshot(snap);
				}
			})
			.catch(() => {
				if (active) {
					setPreviewSnapshot(null);
				}
			})
			.finally(() => {
				if (active) {
					setPreviewLoading(false);
				}
			});

		return () => {
			active = false;
		};
	}, [workspaceId, latestOkSnapId]);

	async function withAction(fn: () => Promise<void>) {
		if (!workspaceId) return;
		setBusy(true);
		setError(null);
		try {
			await fn();
			await load();
		} catch (e) {
			setError(e instanceof Error ? e.message : "Action failed");
		} finally {
			setBusy(false);
		}
	}

	async function handleDelete() {
		if (!workspaceId || !monitor) return;
		setBusy(true);
		setError(null);
		try {
			await api.deleteMonitor(workspaceId, monitor.id);
			invalidateCachePrefix(cacheKeys.monitors(workspaceId));
			invalidateCachePrefix(cacheKeys.usage(workspaceId));
			invalidateCachePrefix(`alerts:${workspaceId}:`);
			invalidateCachePrefix(cacheKeys.alertsSummary(workspaceId));
			invalidateCachePrefix(`activity:${workspaceId}:`);
			invalidateCachePrefix(`runLogs:${workspaceId}:`);
			router.push("/monitors");
		} catch (e) {
			setError(e instanceof Error ? e.message : "Delete failed");
			setBusy(false);
		}
	}

	async function retryCheck() {
		if (!workspaceId || !monitor) return;
		setBusy(true);
		setError(null);
		setPollTimedOut(false);
		setPollSlow(false);
		pollStartedAt.current = Date.now();
		try {
			try {
				await api.runMonitor(workspaceId, monitor.id);
			} catch (e) {
				// Stuck active run: backend may re-queue after 90s; surface other errors.
				if (!(e instanceof ApiError && e.status === 409)) throw e;
			}
			await load();
		} catch (e) {
			setError(e instanceof Error ? e.message : "Failed to start check");
			pollStartedAt.current = null;
		} finally {
			setBusy(false);
		}
	}

	async function handleShare() {
		if (!workspaceId || !monitor) return;
		setShareBusy(true);
		setShareMsg(null);
		setShareError(null);
		try {
			const days = shareExpiresDays ? Number(shareExpiresDays) : undefined;
			const created = await api.createShareLink(workspaceId, monitor.id, days);
			setShareUrl(`${window.location.origin}${created.url}`);
			setShareMsg("Share link created — anyone with this URL can view changes (shown only once).");
			setShareOpen(true);
			await loadShareLinks(workspaceId, monitor.id);
		} catch (e) {
			if (e instanceof ApiError && e.status === 403) {
				setShareError("Only workspace admins or owners can create share links.");
			} else {
				setShareError(e instanceof Error ? e.message : "Failed to create share link");
			}
		} finally {
			setShareBusy(false);
		}
	}

	async function handleRevokeShareLink(linkId: string) {
		if (!workspaceId || !monitor) return;
		setRevokingLinkId(linkId);
		setShareError(null);
		try {
			await api.revokeShareLink(workspaceId, monitor.id, linkId);
			shareRequestSeq.current += 1;
			setShareLinks((prev) => prev.filter((item) => item.id !== linkId));
		} catch (e) {
			if (e instanceof ApiError && e.status === 403) {
				setShareError("Only workspace admins or owners can revoke share links.");
			} else {
				setShareError(e instanceof Error ? e.message : "Failed to revoke share link");
			}
		} finally {
			setRevokingLinkId(null);
		}
	}

	function toggleSharePanel() {
		const next = !shareOpen;
		setShareOpen(next);
		if (next && workspaceId && monitor) {
			void loadShareLinks(workspaceId, monitor.id);
		}
	}

	function copyShare() {
		if (!shareUrl) return;
		void copyToClipboard(shareUrl).then((ok) =>
			setShareMsg(ok ? "Copied to clipboard." : shareUrl),
		);
	}

	async function handleRefreshBrand() {
		if (!workspaceId || !monitor) return;
		setBrandRefreshing(true);
		setError(null);
		const baseline = monitor.brand?.preview_at ?? null;
		try {
			const updated = await api.enrichBrand(workspaceId, monitor.id);
			setHeroFailed(false);
			setHeroErrorUrl(null);
			setScreenshotFailed(false);
			setMonitor(updated);
			if (updated.mode !== "json_field") {
				void waitForLivePreview(workspaceId, baseline);
			}
		} catch (e) {
			setError(e instanceof Error ? e.message : "Failed to refresh website thumbnail");
		} finally {
			setBrandRefreshing(false);
		}
	}

	if (loading) return <SkeletonHero />;
	if (!monitor) {
		return <ErrorBox message={error ?? "Monitor not found"} />;
	}

	const latestRun = runs[0] ?? null;
	const latestTerminal = runs.find((r) => TERMINAL.has(r.status)) ?? null;
	const succeededRuns = runs.filter((r) => r.status === "succeeded" && r.snapshot_id);
	const latestOkRun = succeededRuns[0] ?? null;
	const latestChange = changes[0] ?? null;
	const hasSuccessfulSnapshot = Boolean(latestOkRun);
	// Full result panel: after create (?fresh=1), or while any check is in flight.
	const showResultCard =
		showFreshBanner || polling || Boolean(latestRun && isActiveRun(latestRun));
	// Brand preview (og:image) is the default when available and working;
	// live web screenshot is the fallback (or selectable via the Web toggle).
	const brandHero = brandHeroUrl(monitor.brand);
	const upstreamHero = monitor.brand?.hero_url || null;
	const heroSrc = !heroFailed
		? brandHero
		: upstreamHero !== null && upstreamHero !== heroErrorUrl
			? upstreamHero
			: null;
	const pageShot = livePreviewUrl(monitor.brand);
	const showScreenshot =
		!!pageShot && !screenshotFailed && (!showBrandImage || !heroSrc);
	const activeCoverSrc = showScreenshot ? pageShot : heroSrc;
	const hostname = brandHostname(monitor.url);
	const trimmedMonitorUrl = monitor.url.trim();
	const safeMonitorUrl = /^https?:\/\//i.test(trimmedMonitorUrl) ? trimmedMonitorUrl : null;
	const unreadCount = changes.filter((c) => !c.is_read && !c.is_noise).length;
	const changesCapped = changes.length >= 50;
	const statusLabel =
		unreadCount > 0
			? changesCapped
				? `${unreadCount} unread (last 50)`
				: `${unreadCount} unread`
			: changesCapped
				? "No recent unread (last 50)"
				: "All clear";
	const lastCheckedIso = latestTerminal?.finished_at ?? latestTerminal?.started_at ?? null;
	const activeShareCount = shareLinks.filter(
		(link) =>
			link.enabled &&
			!(link.expires_at && Date.parse(link.expires_at) <= shareNowMs),
	).length;

	return (
		<div>
			{/* Hero Header Banner (WebDog-style web + brand preview) */}
			<div className="mb-8 overflow-hidden rounded-2xl border border-[var(--hairline)] bg-[var(--surface-1)]">
				{/* Top Cover Preview Banner */}
				<div className="group relative h-40 overflow-hidden bg-[var(--surface-2)] sm:h-48">
					<BrandCoverImage
						src={activeCoverSrc}
						alt={
							showScreenshot
								? `${monitor.name} web preview`
								: `${monitor.name} brand preview`
						}
						title={monitor.brand?.title || monitor.name}
						hostname={hostname}
						onError={() => {
							if (showScreenshot) {
								setScreenshotFailed(true);
							} else if (heroSrc) {
								setHeroFailed(true);
								setHeroErrorUrl(heroSrc);
							}
						}}
					/>
					{/* Source label + controls */}
					<div className="absolute top-3 left-3 z-10 rounded-full border border-white/15 bg-black/55 px-2.5 py-1 text-[10px] font-medium text-white/90 backdrop-blur-md">
						{showScreenshot
							? "web preview"
							: heroSrc
							? "og:image"
							: "brand card"}
					</div>
					<div className="absolute top-3 right-3 z-10 flex items-center gap-2">
						{pageShot && heroSrc && (
							<div
								role="group"
								aria-label="Preview source"
								className="inline-flex items-center gap-0.5 rounded-full border border-white/20 bg-black/60 p-1 text-[11px] font-medium text-white backdrop-blur-md"
							>
								<button
									type="button"
									aria-pressed={showBrandImage}
									onClick={() => setShowBrandImage(true)}
									className={`rounded-full px-2 py-0.5 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white ${showBrandImage ? "bg-white/20 text-white" : "text-white/60 hover:text-white"}`}
									title="Show the site's og:image brand preview"
								>
									Brand
								</button>
								<button
									type="button"
									aria-pressed={!showBrandImage}
									onClick={() => setShowBrandImage(false)}
									className={`rounded-full px-2 py-0.5 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white ${!showBrandImage ? "bg-white/20 text-white" : "text-white/60 hover:text-white"}`}
									title="Show the live web screenshot"
								>
									Web
								</button>
							</div>
						)}
						<button
							type="button"
							onClick={handleRefreshBrand}
							disabled={brandRefreshing || previewCapturing}
							className="inline-flex items-center gap-1.5 rounded-full border border-white/20 bg-black/60 backdrop-blur-md px-2.5 py-1 text-[11px] font-medium text-white hover:bg-black/80 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-white transition shadow-sm"
							title="Re-scrape brand metadata and capture a new web preview"
						>
							<svg
								className={`size-3 ${brandRefreshing || previewCapturing ? "animate-spin motion-reduce:animate-none" : ""}`}
								fill="none"
								viewBox="0 0 24 24"
								stroke="currentColor"
								aria-hidden="true"
							>
								<path
									strokeLinecap="round"
									strokeLinejoin="round"
									strokeWidth={2}
									d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
								/>
							</svg>
							{brandRefreshing
								? "Refreshing…"
								: previewCapturing
								? "Capturing web preview…"
								: "Update preview"}
						</button>
					</div>
				</div>

				{/* Floating Header Content */}
				<div className="relative z-10 px-5 pb-5 sm:px-6 sm:pb-6">
					<div className="-mt-10 flex flex-wrap items-end justify-between gap-4">
						<div className="flex size-20 items-center justify-center overflow-hidden rounded-2xl border border-[var(--hairline)] bg-[var(--surface-1)] p-1.5 shadow-sm">
							<BrandLogo brand={monitor.brand} name={monitor.name} domain={monitor.url} size={64} />
						</div>
						<div className="flex flex-wrap items-center gap-2">
							{safeMonitorUrl ? (
								<a
									href={safeMonitorUrl}
									target="_blank"
									rel="noreferrer"
									className={buttonClass({ variant: "secondary", size: "sm" })}
								>
									Visit site ↗
								</a>
							) : null}
							<Link
								href={`/monitors/${monitor.id}/edit`}
								className={buttonClass({ variant: "secondary", size: "sm" })}
							>
								Edit
							</Link>
							<Button
								size="sm"
								disabled={busy}
								onClick={() => void retryCheck()}
							>
								Run now
							</Button>
							{monitor.enabled ? (
								<Button
									size="sm"
									variant="secondary"
									disabled={busy}
									onClick={() =>
										withAction(async () => {
											await api.pauseMonitor(workspaceId!, monitor.id);
											invalidateCachePrefix(cacheKeys.monitors(workspaceId!));
										})
									}
								>
									Pause
								</Button>
							) : (
								<Button
									size="sm"
									variant="secondary"
									disabled={busy}
									onClick={() =>
										withAction(async () => {
											await api.resumeMonitor(workspaceId!, monitor.id);
											invalidateCachePrefix(cacheKeys.monitors(workspaceId!));
										})
									}
								>
									Resume
								</Button>
							)}
							<Button
								size="sm"
								variant="secondary"
								disabled={busy}
								onClick={toggleSharePanel}
								aria-expanded={shareOpen}
							>
								{activeShareCount > 0 ? `Share (${activeShareCount})` : "Share"}
							</Button>
							<ConfirmButton
								variant="danger"
								size="sm"
								busy={busy}
								error={error}
								onConfirm={handleDelete}
								title="Delete this monitor?"
								body="This permanently deletes the monitor and all of its check history and change events."
							>
								Delete
							</ConfirmButton>
						</div>
					</div>

					<div className="mt-3.5 min-w-0">
						<div className="flex flex-wrap items-center gap-2">
							<h1 className="truncate text-xl sm:text-2xl font-bold tracking-tight text-[var(--fg)]">
								{monitor.brand?.title || monitor.name}
							</h1>
							<ModeBadge mode={monitor.mode} />
							<Badge tone={monitor.enabled ? "success" : "warn"}>
								{monitor.enabled ? "active" : "paused"}
							</Badge>
							{workspaceId ? (
								<img
									src={api.badgeUrl(workspaceId, monitor.id)}
									alt="status badge"
									width={120}
									height={20}
									className="h-5 w-auto rounded"
									loading="lazy"
								/>
							) : null}
							{sseConnected ? <span role="status" aria-label="Live updates connected" className="h-2 w-2 rounded-full bg-[var(--semantic-success)] animate-pulse" title="Live updates connected" /> : null}
						</div>
						{safeMonitorUrl ? (
							<a
								href={safeMonitorUrl}
								target="_blank"
								rel="noreferrer"
								className="mt-1 inline-block truncate font-mono text-xs text-[var(--ink-subtle)] hover:text-[var(--primary)]"
							>
								{monitor.url}
							</a>
						) : (
							<span className="mt-1 inline-block truncate font-mono text-xs text-[var(--ink-subtle)]">
								{monitor.url}
							</span>
						)}
						{monitor.brand?.description ? (
							<ExpandableDescription
								text={monitor.brand.description}
								className="mt-2.5 max-w-2xl"
							/>
						) : null}
						<div className="mt-3.5 flex flex-wrap items-center gap-2.5 text-xs">
							<Badge tone={unreadCount > 0 ? "info" : "success"}>
								{statusLabel}
								{lastCheckedIso ? ` · checked ${relativeTime(lastCheckedIso)}` : ""}
							</Badge>
							<span className="text-[var(--ink-subtle)]">
								every {monitor.schedule_interval_minutes}m
							</span>
							{monitor.tags?.map((tag) => (
								<Badge key={tag} tone="neutral">
									#{tag}
								</Badge>
							))}
						</div>
					</div>
				</div>
			</div>

					{error ? <ErrorBox message={error} /> : null}

			{shareOpen || shareUrl ? (
				<Card className="mb-8 space-y-4 border-[var(--hairline-strong)] bg-[var(--surface-1)]">
					<div className="flex flex-wrap items-start justify-between gap-3">
						<div>
							<p className="section-label">Public share links</p>
							<p className="mt-1 text-xs text-[var(--ink-subtle)]">
								Anyone with an active link can view this monitor&apos;s public change log without signing in.
							</p>
						</div>
						<Button
							type="button"
							size="sm"
							variant="ghost"
							aria-label="Close share panel"
							onClick={() => {
								setShareOpen(false);
								setShareUrl(null);
								setShareMsg(null);
							}}
						>
							Close
						</Button>
					</div>

					{canCreateShareLinks ? (
						<div className="flex flex-wrap items-center gap-2">
							<Select
								aria-label="Share link expiration"
								value={shareExpiresDays}
								onChange={(e) => setShareExpiresDays(e.target.value)}
								className="w-52"
							>
								<option value="">Expires in 30 days (default)</option>
								<option value="7">Expires in 7 days</option>
								<option value="30">Expires in 30 days</option>
								<option value="90">Expires in 90 days</option>
							</Select>
							<Button
								type="button"
								size="sm"
								disabled={busy || shareBusy}
								onClick={handleShare}
							>
								{shareBusy ? "Creating…" : "Create share link"}
							</Button>
						</div>
					) : (
						<p className="text-xs text-[var(--ink-subtle)]">
							Ask a workspace admin to create new public share links.
						</p>
					)}

					{shareUrl ? (
						<div className="rounded-[8px] border border-[color:color-mix(in_srgb,var(--semantic-success)_30%,transparent)] bg-[color:color-mix(in_srgb,var(--semantic-success)_5%,transparent)] p-3">
							<div className="flex flex-wrap items-start justify-between gap-3">
								<div className="min-w-0 flex-1">
									<p className="text-xs font-medium text-[var(--fg)]">New share URL</p>
									<a
										href={shareUrl}
										target="_blank"
										rel="noreferrer"
										className="mt-1 block truncate text-sm text-[var(--primary)] hover:opacity-80"
									>
										{shareUrl}
									</a>
								</div>
								<Button type="button" size="sm" variant="secondary" onClick={copyShare}>
									Copy
								</Button>
							</div>
							{shareMsg ? (
								<p className="mt-2 text-xs text-[var(--ink-subtle)]">{shareMsg}</p>
							) : null}
						</div>
					) : null}

					{shareError ? <ErrorBox message={shareError} /> : null}

					<div className="space-y-2">
						{shareLinksLoading && shareLinks.length === 0 ? (
							<p className="text-xs text-[var(--ink-subtle)]">Loading share links…</p>
						) : shareLinks.length === 0 ? (
							<p className="rounded-[8px] border border-dashed border-[var(--hairline-strong)] px-3 py-4 text-center text-xs text-[var(--ink-subtle)]">
								No share links created yet.
							</p>
						) : (
							shareLinks.map((link) => {
								const isExpired = Boolean(
									link.expires_at && Date.parse(link.expires_at) <= shareNowMs,
								);
								const linkStatus = !link.enabled
									? "disabled"
									: isExpired
									? "expired"
									: "active";
								const statusTone = !link.enabled
									? "neutral"
									: isExpired
									? "warn"
									: "success";
								const label = link.note?.trim() || `Link ${link.token_prefix}…`;
								const canRevokeThisLink =
									canRevokeShareLinks ||
									(currentUserId !== null &&
										link.created_by_user_id === currentUserId);
								return (
									<div
										key={link.id}
										className="flex flex-wrap items-center justify-between gap-3 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3.5 py-2.5"
									>
										<div className="min-w-0 flex-1 space-y-1">
											<div className="flex flex-wrap items-center gap-2">
												<span className="truncate text-sm font-medium text-[var(--fg)]">
													{label}
												</span>
												{link.note?.trim() ? (
													<span className="font-mono text-xs text-[var(--ink-subtle)]">
														{link.token_prefix}…
													</span>
												) : null}
												<Badge tone={statusTone}>{linkStatus}</Badge>
											</div>
											<p className="text-xs text-[var(--ink-subtle)]">
												Created {new Date(link.created_at).toLocaleDateString()} (
												{relativeTime(link.created_at)}) ·{" "}
												{link.expires_at
													? `${isExpired ? "Expired" : "Expires"} ${new Date(link.expires_at).toLocaleDateString()}`
													: "No expiration"}
											</p>
										</div>
										<Button
											type="button"
											size="sm"
											variant="ghost"
											disabled={!canRevokeThisLink || revokingLinkId === link.id}
											title={
												canRevokeThisLink
													? undefined
													: "Ask a workspace admin or the link creator to revoke this share link"
											}
											onClick={() => handleRevokeShareLink(link.id)}
										>
											{revokingLinkId === link.id ? "Revoking…" : "Revoke"}
										</Button>
									</div>
								);
							})
						)}
					</div>
				</Card>
			) : null}

			{showResultCard ? (
				<Card className="mb-8 border-[var(--hairline)] bg-[var(--surface-1)]">
					<div className="flex flex-wrap items-start justify-between gap-3">
						<div>
							<p className="section-label">
								{showFreshBanner ? "First check result" : "Check result"}
							</p>
							{showPollTimedOut && !latestTerminal ? (
								<div className="mt-3 space-y-3">
									<div className="flex flex-wrap items-center gap-2">
										<Badge tone="warn">taking too long</Badge>
										<span className="text-sm font-medium text-[var(--fg)]">
											Check is stuck or the worker is offline
										</span>
									</div>
									<p className="text-sm text-[var(--ink-muted)]">
										No status change for{" "}
										{Math.round(POLL_MAX_MS / 1000)}s. Common causes: worker not
										listening on the right queue, Redis disconnect, or a lost
										job after restart. Still watching — if the check finishes,
										this page updates on its own.
									</p>
									<div className="flex flex-wrap gap-2">
										<Button type="button" disabled={busy} onClick={retryCheck}>
											Retry check
										</Button>
										<ConfirmButton
											variant="danger"
											busy={busy}
											error={error}
											onConfirm={handleDelete}
											title="Delete this monitor?"
											body="This permanently deletes the monitor and all of its check history and change events."
										>
											Delete this monitor
										</ConfirmButton>
									</div>
								</div>
							) : polling ||
								(latestRun && isActiveRun(latestRun)) ||
								(showFreshBanner && !latestTerminal) ? (
								<div className="mt-3 flex items-center gap-3">
									<div className="h-5 w-5 animate-spin rounded-full border-2 border-[var(--primary)] border-t-transparent" />
									<div>
										<p className="text-sm font-medium text-[var(--fg)]">
											{latestRun?.status === "running"
												? "Fetching page…"
												: "Waiting for worker…"}
											{latestRun ? ` (${latestRun.status})` : ""}
										</p>
										<p className="mt-0.5 text-xs text-[var(--ink-subtle)]">
											{showPollSlow
												? "This is taking longer than usual. If it stays queued, the browser/HTTP worker may be offline."
												: "Fetching the page and building a baseline. This usually takes a few seconds."}
										</p>
										{showPollSlow ? (
											<Button
												type="button"
												size="sm"
												variant="secondary"
												className="mt-2"
												disabled={busy}
												onClick={retryCheck}
											>
												Retry now
											</Button>
										) : null}
									</div>
								</div>
							) : latestTerminal?.status === "succeeded" ? (
								<div className="mt-3 space-y-2">
									<div className="flex flex-wrap items-center gap-2">
										<Badge tone="success">succeeded</Badge>
										<span className="text-sm font-medium text-[var(--fg)]">
											Baseline captured
										</span>
									</div>
									<p className="text-sm text-[var(--ink-muted)]">
										First success sets the baseline without an alert. Future
										checks will notify you only when content changes.
									</p>
									<div className="flex flex-wrap gap-3 text-xs text-[var(--ink-subtle)]">
										{latestTerminal.http_status != null ? (
											<span>HTTP {latestTerminal.http_status}</span>
										) : null}
										{latestTerminal.latency_ms != null ? (
											<span>{latestTerminal.latency_ms} ms</span>
										) : null}
										{latestTerminal.finished_at ? (
											<span>
												{new Date(latestTerminal.finished_at).toLocaleString()}
											</span>
										) : null}
									</div>
								</div>
							) : latestTerminal?.status === "failed" ? (
								<div className="mt-3 space-y-2">
									<div className="flex flex-wrap items-center gap-2">
										<Badge tone="danger">failed</Badge>
										<span className="text-sm font-medium text-[var(--fg)]">
											{latestTerminal.error_code ?? "Check failed"}
										</span>
									</div>
									<p className="text-sm text-[var(--ink-muted)]">
										{latestTerminal.error_message ||
											"The first check did not complete successfully."}
									</p>
								</div>
							) : (
								<p className="mt-3 text-sm text-[var(--ink-muted)]">
									No finished run yet. If this stays empty, ensure the worker is
									running, then click Run now.
								</p>
							)}
						</div>
						{showFreshBanner && latestTerminal ? (
							<div className="flex flex-wrap gap-2">
								<Button
									type="button"
									onClick={() => {
										setShowFreshBanner(false);
										router.replace(`/monitors/${monitor.id}`, {
											scroll: false,
										});
									}}
								>
									Keep monitoring
								</Button>
								<ConfirmButton
									variant="danger"
									busy={busy}
									error={error}
									onConfirm={handleDelete}
									title="Delete this monitor?"
									body="This permanently deletes the monitor and all of its check history and change events."
								>
									Delete this monitor
								</ConfirmButton>
								{latestTerminal.status === "failed" ? (
									<Link
										href={`/monitors/${monitor.id}/edit`}
										className={buttonClass({ variant: "secondary" })}
									>
										Edit &amp; retry
									</Link>
								) : null}
							</div>
						) : null}
					</div>

				</Card>
			) : null}

			{/* AI Change Summaries — works on 1st add (baseline) and on every change */}
			<section className="mb-8">
				<div className="mb-3 flex flex-wrap items-center justify-between gap-3">
					<div>
						<h2 className="text-sm font-semibold tracking-tight text-[var(--ink)]">
							AI Change Summaries
						</h2>
						<p className="mt-1 text-xs text-[var(--ink-subtle)]">
							Each change gets a 1–2 sentence summary with category and impact.
						</p>
					</div>
					{latestChange ? (
						<Link
							href={`/changes/${latestChange.id}`}
							className="inline-flex items-center gap-1 text-xs font-medium text-[var(--primary)] hover:opacity-80"
						>
							View full diff &amp; history →
						</Link>
					) : null}
				</div>

				{latestChange ? (() => {
					// The stored summary is the model's own text; the title and the
					// impact live in their own columns. A triaged change prefixes
					// the summary with a marker line that explains why it was held.
					const parts = parseSummaryParts(latestChange.ai_summary);
					const title = latestChange.title?.trim() || null;
					const reason = parts.reason;
					const summaryBody =
						stripDecoration(parts.detail, title) ||
						latestChange.diff_summary ||
						"Page content changed.";
					const isHeuristic =
						!title &&
						!latestChange.impact &&
						latestChange.confidence == null &&
						(summaryBody.toLowerCase().includes("likely") ||
							summaryBody.startsWith("Content changed"));
					const impact = latestChange.impact || parseImpact(latestChange.ai_summary);
					const hasDiffTelemetry = Boolean(
						latestChange.diff_summary &&
							latestChange.diff_summary !== parts.detail &&
							latestChange.diff_summary !== summaryBody,
					);

					return (
						<div className="overflow-hidden rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] p-5">
							<div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--hairline)] pb-3">
								<div className="flex flex-wrap items-center gap-2">
									<span className="inline-flex items-center gap-1 text-[11px] font-bold uppercase tracking-wider text-[var(--primary)]">
										<svg className="size-3.5" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
											<path d="M12 2l2.4 7.2L22 12l-7.6 2.8L12 22l-2.4-7.2L2 12l7.6-2.8L12 2z" />
										</svg>
										AI Intelligence
									</span>
									<CategoryBadge category={latestChange.change_category} />
									<ImpactBadge impact={impact} />
									{typeof latestChange.confidence === "number" ? (
										<span className="inline-flex items-center gap-1 rounded-full border border-[var(--hairline)] bg-[var(--surface-2)] px-2 py-0.5 text-[10px] font-semibold text-[var(--ink-muted)]">
											✦ {Math.round(latestChange.confidence <= 1 ? latestChange.confidence * 100 : latestChange.confidence)}% confidence
										</span>
									) : null}
									{latestChange.is_noise ? (
										<Badge tone="warn">noise held</Badge>
									) : (
										<Badge tone="success">signal</Badge>
									)}
									{isHeuristic ? (
										<span className="inline-flex items-center gap-1 rounded-full bg-[color:color-mix(in_srgb,var(--warn)_10%,transparent)] px-2 py-0.5 text-[10px] font-medium text-[var(--warn)]">
											Heuristic preview
										</span>
									) : null}
									<span className="text-xs text-[var(--ink-subtle)] font-mono">
										{new Date(latestChange.created_at).toLocaleString()}
									</span>
								</div>
								<Link
									href={`/changes/${latestChange.id}`}
									className={buttonClass({ variant: "secondary", size: "sm" })}
								>
									Inspect Diff →
								</Link>
							</div>

							<div className="mt-3.5">
								{title ? (
									<h3 className="text-base font-semibold text-[var(--ink)]">
										{title}
									</h3>
								) : null}
								{reason ? (
									<p className="mt-1 text-xs font-medium text-[var(--warn)]">
										Held as noise: {reason}
									</p>
								) : null}
								<p className={`text-sm leading-relaxed text-[var(--fg)] ${title || reason ? "mt-1.5" : "font-medium"}`}>
									{summaryBody}
								</p>
								{hasDiffTelemetry ? (
									<div className="mt-3 flex items-center gap-2 pt-2.5 border-t border-[var(--hairline)] text-[11px] font-mono text-[var(--ink-subtle)]">
										<span>Diff telemetry:</span>
										<span>{latestChange.diff_summary}</span>
									</div>
								) : null}
							</div>
						</div>
					);
				})() : hasSuccessfulSnapshot ? (
					<div className="rounded-lg border border-[color:color-mix(in_srgb,var(--semantic-success)_30%,transparent)] bg-[color:color-mix(in_srgb,var(--semantic-success)_5%,transparent)] p-5">
						<div className="flex items-start gap-3">
							<span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-[color:color-mix(in_srgb,var(--semantic-success)_15%,transparent)] text-[var(--semantic-success)]">
								✓
							</span>
							<div className="min-w-0 flex-1">
								<h3 className="text-sm font-semibold text-[var(--fg)]">Monitoring active — waiting for changes</h3>
								<p className="mt-1 text-xs leading-relaxed text-[var(--ink-muted)]">
									{succeededRuns.length > 1
										? `Baseline active · last checked ${latestOkRun?.finished_at ? new Date(latestOkRun.finished_at).toLocaleString() : ""}`
										: `Baseline captured ${latestOkRun?.finished_at ? new Date(latestOkRun.finished_at).toLocaleString() : ""}`}
									{" · "}
									Next check {monitor.next_run_at ? new Date(monitor.next_run_at).toLocaleString() : `every ${monitor.schedule_interval_minutes}m`} · <ModeBadge mode={monitor.mode} />
								</p>
								<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
									When a change is detected you&apos;ll get a titled summary + impact here and in Alerts.
								</p>
							</div>
						</div>
					</div>
				) : polling || (latestRun && isActiveRun(latestRun)) ? (
					<div className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] p-5">
						<div className="flex items-center gap-3">
							<div className="h-5 w-5 animate-spin rounded-full border-2 border-[var(--primary)] border-t-transparent" />
							<div>
								<p className="text-sm font-medium text-[var(--fg)]">Capturing baseline…</p>
								<p className="text-xs text-[var(--ink-subtle)]">First success creates the baseline — summaries appear after the first real change.</p>
							</div>
						</div>
					</div>
				) : (
					<div className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] p-5">
						<p className="text-sm font-medium text-[var(--fg)]">No baseline yet</p>
						<p className="mt-1 text-xs leading-relaxed text-[var(--ink-muted)]">
							Run a check to capture the baseline. AI summaries are generated for each change after that.
						</p>
						<div className="mt-3 flex flex-wrap items-center gap-2">
							<ModeBadge mode={monitor.mode} />
							<Badge tone="neutral">every {monitor.schedule_interval_minutes}m</Badge>
						</div>
					</div>
				)}
			</section>

		{/* Failing is not changing: an outage banner visually distinct from content changes */}
			{(monitor.consecutive_failures ?? 0) > 0 ? (() => {
				const lastFailed = runs.find((r) => r.status === "failed");
				return (
					<div
						role="alert"
						className="mb-8 rounded-lg border border-[color:color-mix(in_srgb,var(--danger)_30%,transparent)] bg-[color:color-mix(in_srgb,var(--danger)_5%,transparent)] p-5"
					>
						<div className="flex items-start gap-3">
							<span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-[color:color-mix(in_srgb,var(--danger)_15%,transparent)] text-base font-bold text-[var(--danger)]">
								!
							</span>
							<div className="min-w-0 flex-1">
								<h3 className="text-sm font-semibold text-[var(--fg)]">
									Monitor is failing — an outage, not a content change
								</h3>
								<p className="mt-1 text-xs leading-relaxed text-[var(--ink-muted)]">
									Failed {monitor.consecutive_failures} time{(monitor.consecutive_failures ?? 0) === 1 ? "" : "s"} in a row
									{lastFailed?.finished_at ? ` · last failure ${new Date(lastFailed.finished_at).toLocaleString()}` : ""}.
									No change alerts fire while checks fail — a separate failure notice goes to your channels instead.
								</p>
								{lastFailed?.error_code || lastFailed?.error_message ? (
									<p className="mt-1.5 truncate font-mono text-xs text-[var(--danger)]">
										{lastFailed.error_code}
										{lastFailed.error_message ? ` — ${lastFailed.error_message}` : ""}
									</p>
								) : null}
							</div>
						</div>
					</div>
				);
			})() : null}

			{/* Latest captured content — always visible when a successful snapshot exists */}
			{hasSuccessfulSnapshot ? (
				<section className="mb-8">
					<SectionTitle>Latest captured content</SectionTitle>
					<CapturedContentPreview
						monitor={monitor}
						snapshot={previewSnapshot}
						run={latestOkRun}
						loading={previewLoading}
						onEnableJs={() => router.push(`/monitors/${monitor.id}/edit`)}
					/>
				</section>
			) : null}

			{monitor.screenshots_enabled || monitor.mode === "visual" ? (
				<section className="mb-8">
					<SectionTitle>Visual diff</SectionTitle>
					{(() => {
						// Screenshot keys are per run. Visual monitors store the exact
						// capture the hash was computed from on every check; other modes
						// store one per signal change (alert-screenshot worker). Noise
						// changes never get a file, so they are skipped here.
						const shotChanges = changes.filter((c) => !c.is_noise).slice(0, 2);
						const afterChange = shotChanges[0] ?? null;
						const beforeChange = shotChanges[1] ?? null;

						// For visual monitors, baseline runs also capture a screenshot.
						// If there is only 1 change, compare against the preceding succeeded run.
						const afterRunId = afterChange?.run_id;
						const afterRunIdx = runs.findIndex((r) => r.id === afterRunId);
						const afterRun = afterRunIdx >= 0 ? runs[afterRunIdx] : null;
						const priorRun =
							afterRunIdx >= 0
								? runs.slice(afterRunIdx + 1).find((r) => r.status === "succeeded")
								: null;
						const beforeRunId =
							beforeChange?.run_id || (monitor.mode === "visual" ? priorRun?.id : null);

						const after = afterRunId
							? screenshotUrl(
									`screenshots/${monitor.id}/${afterRunId}.png`,
									afterChange?.screenshot_url ?? afterRun?.screenshot_url,
								)
							: null;
						const before = beforeRunId
							? screenshotUrl(
									`screenshots/${monitor.id}/${beforeRunId}.png`,
									beforeChange?.screenshot_url ?? priorRun?.screenshot_url,
								)
							: null;

						const beforeCaption = beforeChange
							? new Date(beforeChange.created_at).toLocaleString()
							: priorRun?.finished_at
							? new Date(priorRun.finished_at).toLocaleString()
							: null;
						const afterCaption = afterChange
							? new Date(afterChange.created_at).toLocaleString()
							: null;
						const hasComparison = Boolean(before && after);

						return (
							<>
								<VisualDiff
									before={before}
									after={after}
									beforeCaption={beforeCaption}
									afterCaption={afterCaption}
									emptyMessage={
										monitor.mode === "visual"
											? undefined
											: "Before/after change screenshots will appear here once changes are detected."
									}
								/>
								{!hasComparison ? (
									<p className="mt-2 text-xs text-[var(--ink-subtle)]">
										{shotChanges.length === 0
											? "Screenshots attach to detected changes — none recorded yet. The visual comparison will appear here once a change is detected."
											: "One change captured so far — the prior state screenshot is unavailable."}
									</p>
								) : null}
							</>
						);
					})()}
				</section>
			) : null}

			<div className="mb-8 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
				<Card className="!p-4">
					<p className="section-label">Status</p>
					<div className="mt-2.5">
						<Badge tone={monitor.enabled ? "success" : "warn"}>
							{monitor.enabled ? "active" : "paused"}
						</Badge>
					</div>
				</Card>
				<Card className="!p-4">
					<p className="section-label">Mode</p>
					<div className="mt-2.5">
						<ModeBadge mode={monitor.mode} />
					</div>
					{monitor.css_selector ? (
						<p className="mt-2 truncate font-mono text-xs text-[var(--ink-subtle)]">
							{monitor.css_selector}
						</p>
					) : null}
				</Card>
				<Card className="!p-4">
					<p className="section-label">Renderer</p>
					<p className="mt-2.5 text-sm font-medium text-[var(--fg)]">
						{monitor.js_required || monitor.mode === "visual"
							? "Playwright (JS)"
							: "HTTP"}
					</p>
				</Card>
				<Card className="!p-4">
					<p className="section-label">Schedule</p>
					<p className="mt-2.5 text-sm font-medium text-[var(--fg)]">
						Every {monitor.schedule_interval_minutes} min
					</p>
				</Card>
				<Card className="!p-4">
					<p className="section-label">Failures in a row</p>
					<p className="mt-2.5 text-sm font-medium text-[var(--fg)]">
						{monitor.consecutive_failures ?? 0}
					</p>
				</Card>
			</div>

			{VALUE_HISTORY_MODES.includes(monitor.mode) ? (
				<section className="mb-10">
					<SectionTitle>Value history</SectionTitle>
					<Card>
						<ValueChart points={valuePoints} />
					</Card>
				</section>
			) : null}

			<section className="mb-10">
				<SectionTitle>Recent runs</SectionTitle>
				<div className="overflow-hidden rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)]">
					<div className="overflow-x-auto">
						<table className="w-full text-left text-sm">
							<thead>
								<tr className="border-b border-[var(--hairline)] bg-[var(--surface-1)]">
									{["Status", "HTTP", "Latency", "Error", "Finished"].map(
										(h) => (
											<th
												key={h}
												className="px-4 py-3 text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--ink-subtle)]"
											>
												{h}
											</th>
										),
									)}
								</tr>
							</thead>
							<tbody className="divide-y divide-[var(--hairline)]">
								{runs.map((r) => (
									<tr
										key={r.id}
										className="transition hover:bg-[var(--surface-2)]"
									>
										<td className="px-4 py-3">
											<Badge
												tone={
													r.status === "succeeded"
														? "success"
														: r.status === "failed"
															? "danger"
															: "neutral"
												}
											>
												{r.status}
											</Badge>
										</td>
										<td className="px-4 py-3 tabular-nums text-[var(--ink-muted)]">
											{r.http_status ?? "—"}
										</td>
										<td className="px-4 py-3 tabular-nums text-[var(--ink-muted)]">
											{r.latency_ms != null ? `${r.latency_ms}ms` : "—"}
										</td>
										<td
											className="max-w-xs truncate px-4 py-3 text-[var(--ink-muted)]"
											title={
												r.error_message
													? `${r.error_code ?? "error"} — ${r.error_message}`
													: undefined
											}
										>
											{r.error_code ?? "—"}
										</td>
										<td className="px-4 py-3 tabular-nums text-[var(--ink-subtle)]" suppressHydrationWarning>
											<Link href={`/logs/${r.id}`} className="hover:text-[var(--primary)]">
												{r.finished_at
													? new Intl.DateTimeFormat(undefined, {
															dateStyle: "medium",
															timeStyle: "short",
														}).format(new Date(r.finished_at))
													: "View run"}
											</Link>
										</td>
									</tr>
								))}
								{runs.length === 0 ? (
									<tr>
										<td
											colSpan={5}
											className="px-4 py-10 text-center text-[var(--ink-subtle)]"
										>
											{polling
												? "First check is running…"
												: 'No runs yet. Click "Run now".'}
										</td>
									</tr>
								) : null}
							</tbody>
						</table>
					</div>
				</div>
			</section>

			<section>
				<SectionTitle>Changes</SectionTitle>
				<div className="space-y-2">
					{changes.map((c) => {
						const parts = parseSummaryParts(c.ai_summary);
						const headline =
							(c.is_noise ? parts.reason : null) ??
							(composeHeadline(parts, c.title) || c.diff_summary || "Content changed");
						return (
							<Link key={c.id} href={`/changes/${c.id}`} className="block">
								<Card hover className="!py-4">
									<div className="flex flex-wrap items-center gap-2">
										<CategoryBadge category={c.change_category} />
										{c.is_noise ? <Badge tone="warn">noise</Badge> : null}
									</div>
									<p className="mt-2 text-sm text-[var(--fg)]">{headline}</p>
									{c.is_noise && parts.reason && parts.detail ? (
										<p className="mt-1 text-xs text-[var(--ink-subtle)] line-through decoration-[var(--hairline-strong)]">
											{parts.detail}
										</p>
									) : null}
									<p className="mt-1.5 text-xs text-[var(--ink-subtle)]">
										{new Date(c.created_at).toLocaleString()}
									</p>
								</Card>
							</Link>
						);
					})}
					{changes.length === 0 ? (
						<Card>
							<p className="text-sm text-[var(--ink-subtle)]">
								No change events yet. First success creates a baseline without
								an alert.
							</p>
						</Card>
					) : null}
				</div>
			</section>
		</div>
	);
}
