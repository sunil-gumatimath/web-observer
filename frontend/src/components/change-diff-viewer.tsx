"use client";

import { GithubDiff } from "@/components/github-diff";
import { VisualDiff } from "@/components/visual-diff";
import { brandAssetUrl, screenshotUrl } from "@/lib/api";
import { LIST_DIFF_MODES } from "@/lib/modes";
import type { MonitorMode } from "@/lib/types";

function resolveScreenshotRef(
	monitorId: string,
	runId: string | null | undefined,
	url: string | null | undefined,
	{
		suffix = "",
		useBrandAssetOnUnrun = false,
	}: { suffix?: string; useBrandAssetOnUnrun?: boolean } = {},
): string | null {
	if (runId) {
		return screenshotUrl(`screenshots/${monitorId}/${runId}${suffix}.png`, url);
	}
	if (!url) return null;
	return useBrandAssetOnUnrun ? brandAssetUrl(url) : screenshotUrl(null, url);
}

export function ChangeDiffViewer({
	mode,
	monitorId,
	monitorUrl,
	previousText,
	newText,
	diff,
	runId,
	previousRunId,
	screenshotUrl: nextShotUrl,
	previousScreenshotUrl,
	diffScreenshotUrl,
	beforeCaption,
	afterCaption,
	useBrandAssetFallback = false,
}: {
	mode: MonitorMode | string | null | undefined;
	monitorId: string;
	monitorUrl?: string | null;
	previousText?: string | null;
	newText?: string | null;
	diff?: string | null;
	runId?: string | null;
	previousRunId?: string | null;
	screenshotUrl?: string | null;
	previousScreenshotUrl?: string | null;
	diffScreenshotUrl?: string | null;
	beforeCaption?: string | null;
	afterCaption?: string | null;
	useBrandAssetFallback?: boolean;
}) {
	if (mode === "visual") {
		return (
			<div className="space-y-3">
				<VisualDiff
					before={resolveScreenshotRef(monitorId, previousRunId, previousScreenshotUrl, {
						useBrandAssetOnUnrun: useBrandAssetFallback,
					})}
					after={resolveScreenshotRef(monitorId, runId, nextShotUrl, {
						useBrandAssetOnUnrun: useBrandAssetFallback,
					})}
					beforeCaption={beforeCaption}
					afterCaption={afterCaption}
					diffOverlay={
						diffScreenshotUrl
							? resolveScreenshotRef(monitorId, runId, diffScreenshotUrl, {
									suffix: ".diff",
								})
							: null
					}
				/>
				{diff ? (
					<details className="rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-1)] p-3 text-xs">
						<summary className="cursor-pointer font-medium text-[var(--ink-subtle)] hover:text-[var(--fg)]">
							Perceptual hash details
						</summary>
						<pre className="mt-2 font-mono text-[11px] text-[var(--ink)] whitespace-pre-wrap">
							{diff}
						</pre>
					</details>
				) : null}
			</div>
		);
	}

	return (
		<GithubDiff
			before={previousText ?? null}
			after={newText ?? null}
			unifiedDiff={diff}
			baseUrl={monitorUrl ?? undefined}
			stripBullets={LIST_DIFF_MODES.includes(mode as MonitorMode)}
		/>
	);
}
