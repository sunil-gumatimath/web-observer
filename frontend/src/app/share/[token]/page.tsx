"use client";

import { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import Link from "next/link";
import { BrandLogo } from "@/components/brand-logo";
import { BrandCoverImage, ExpandableDescription } from "@/components/brand-preview";
import { Badge, Card, ModeBadge, SectionTitle } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { brandHeroUrl, brandHostname, livePreviewUrl } from "@/lib/brand";
import { parseSummaryParts } from "@/lib/summary";
import type { PublicShare } from "@/lib/types";

function friendlyShareError(err: unknown): string {
  if (err instanceof ApiError && (err.status === 404 || err.status === 410)) {
    return "This share link is invalid, expired, or has been revoked.";
  }
  return "Unable to load this share link right now. Please try again later.";
}

export default function PublicSharePage() {
  const params = useParams<{ token: string }>();
  const token = params?.token ?? "";
  const [data, setData] = useState<PublicShare | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    setData(null);
    setError(null);
    api
      .getPublicShare(token)
      .then((d) => { if (!cancelled) setData(d); })
      .catch((e) => {
        if (!cancelled) {
          setError(friendlyShareError(e));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [token]);

  if (error) {
    return (
      <main className="mx-auto max-w-2xl px-4 py-16 text-center">
        <h1 className="text-xl font-semibold text-[var(--ink)]">Link unavailable</h1>
        <p className="mt-2 text-sm text-[var(--ink-muted)]">{error}</p>
        <Link href="/" className="mt-6 inline-block text-sm text-[var(--primary)] hover:opacity-80">
          Web Observer
        </Link>
      </main>
    );
  }

  if (!data) {
    return (
      <main className="mx-auto max-w-2xl px-4 py-16 text-center text-sm text-[var(--ink-subtle)]">Loading…</main>
    );
  }

  const brand = data.monitor.brand;
  const previewCandidates = [
    livePreviewUrl(brand),
    brandHeroUrl(brand),
    brand?.hero_url || null,
  ];
  const hostname = brandHostname(data.monitor.url);

  return (
    <main className="mx-auto max-w-3xl px-4 py-10">
      <Link href="/" className="text-sm font-semibold tracking-tight text-[var(--primary)] hover:opacity-80">
        Web Observer
      </Link>

      <div className="mt-6 overflow-hidden rounded-2xl border border-[var(--hairline)] bg-[var(--surface-1)]">
        <div className="relative h-36 overflow-hidden bg-[var(--surface-2)] sm:h-44">
          <BrandCoverImage
            sources={previewCandidates}
            alt={`${data.monitor.name} preview`}
            title={brand?.title || data.monitor.name}
            hostname={hostname}
          />
        </div>
        <div className="relative z-10 px-5 pb-5 sm:px-6 sm:pb-6">
          <div className="-mt-10 flex items-end justify-between gap-4">
            <div className="flex size-20 items-center justify-center overflow-hidden rounded-2xl border border-[var(--hairline)] bg-[var(--surface-1)] p-1.5 shadow-sm">
              <BrandLogo
                brand={brand}
                name={data.monitor.name}
                domain={data.monitor.url}
                size={64}
              />
            </div>
            <ModeBadge mode={data.monitor.mode} />
          </div>
          <div className="mt-3.5 min-w-0">
            <h1 className="truncate text-xl font-semibold tracking-tight text-[var(--fg)]">
              {brand?.title || data.monitor.name}
            </h1>
            {/^https?:\/\//i.test(data.monitor.url.trim()) ? (
              <a
                href={data.monitor.url}
                target="_blank"
                rel="noreferrer"
                className="mt-1 inline-block truncate font-mono text-xs text-[var(--ink-subtle)] hover:text-[var(--primary)]"
              >
                {data.monitor.url}
              </a>
            ) : (
              <span className="mt-1 inline-block truncate font-mono text-xs text-[var(--ink-subtle)]">
                {data.monitor.url}
              </span>
            )}
            {brand?.description ? (
              <ExpandableDescription text={brand.description} className="mt-2.5 max-w-2xl" />
            ) : null}
            {data.monitor.watch_note ? (
              <p className="mt-2 text-xs text-[var(--ink-subtle)]">
                Watching: {data.monitor.watch_note}
              </p>
            ) : null}
          </div>
        </div>
      </div>
      {/* Gap: PublicShare exposes no screenshot URLs or run ids, so the
          VisualDiff slider cannot mount here. Screenshot blobs are reachable
          via the public asset endpoint only with a known object key
          (screenshots/{monitor_id}/{run_id}.png), which the public share
          payload does not include. Keep this page auth-free: summaries only. */}
      {data.monitor.mode === "visual" ? (
        <div className="mt-8">
          <SectionTitle>Visual comparison</SectionTitle>
          <Card className="text-sm text-[var(--ink-subtle)]">
            Screenshot comparisons are available in the app. This public link shares change summaries only.
          </Card>
        </div>
      ) : null}

      <div className="mt-8">
        <h2 className="mb-3 text-sm font-semibold uppercase tracking-wide text-[var(--ink-subtle)]">
          Changes ({data.total})
        </h2>
        {data.alerts.length === 0 ? (
          <Card className="text-sm text-[var(--ink-subtle)]">
            No changes detected yet.
          </Card>
        ) : (
          <div className="space-y-3">
            {data.alerts.map((a) => (
              <Card key={a.id} className="space-y-2">
                <div className="flex items-center justify-between gap-3">
                  <Badge tone={a.change_category ? "warn" : "neutral"}>
                    {a.change_category || "change"}
                  </Badge>
                  <span
                    className="text-xs text-[var(--ink-subtle)] font-mono"
                    suppressHydrationWarning
                  >
                    {new Date(a.created_at).toLocaleString()}
                  </span>
                </div>
                {a.title ? (
                  <p className="text-sm font-semibold text-[var(--ink)]">{a.title}</p>
                ) : null}
                {a.impact ? (
                  <p className="text-xs text-[var(--ink-subtle)]">Impact: {a.impact}</p>
                ) : null}
                <p className="text-sm text-[var(--ink)]">
                  {parseSummaryParts(a.ai_summary).detail ||
                    a.diff_summary ||
                    "Content changed."}
                </p>
              </Card>
            ))}
          </div>
        )}
      </div>
    </main>
  );
}
