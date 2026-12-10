"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { brandLogoUrl, brandPreviewUrl, normalizeBrandLookupUrl } from "@/lib/brand";
import type { BrandInfo, Monitor, MonitorMode } from "@/lib/types";
import { ensureWorkspace } from "@/lib/workspace";

export function useUnsavedChangesWarning(active: boolean) {
	useEffect(() => {
		if (!active) return;
		const onBeforeUnload = (e: BeforeUnloadEvent) => {
			e.preventDefault();
			e.returnValue = "";
		};
		window.addEventListener("beforeunload", onBeforeUnload);
		return () => window.removeEventListener("beforeunload", onBeforeUnload);
	}, [active]);
}

function brandInfoFromMonitor(brand: NonNullable<Monitor["brand"]>): BrandInfo {
	return {
		title: brand.title ?? null,
		description: brand.description ?? null,
		logo_url: brandLogoUrl(brand),
		hero_url: brandPreviewUrl(brand),
		assets_available: Boolean(brand.logo_path || brand.hero_path || brand.preview_path),
	};
}

export function useMonitorBrandLookup({
	url,
	mode,
	name,
	onSuggestTitle,
	originalMonitor,
	clearOnEmpty = true,
}: {
	url: string;
	mode: MonitorMode;
	name: string;
	onSuggestTitle: (title: string) => void;
	originalMonitor?: Monitor | null;
	clearOnEmpty?: boolean;
}) {
	const [brand, setBrand] = useState<BrandInfo | null>(null);
	const [brandHeroIdx, setBrandHeroIdx] = useState(0);
	const [brandLoading, setBrandLoading] = useState(false);

	const nameRef = useRef(name);
	const suggestRef = useRef(onSuggestTitle);
	const lookupSeqRef = useRef(0);
	const lookupAbortRef = useRef<AbortController | null>(null);
	const skipInitialLookupRef = useRef<{ url: string; mode: MonitorMode } | null>(null);

	useEffect(() => {
		nameRef.current = name;
	}, [name]);

	useEffect(() => {
		suggestRef.current = onSuggestTitle;
	}, [onSuggestTitle]);

	const seedFromMonitor = useCallback((m: Monitor) => {
		if (!m.brand) return;
		skipInitialLookupRef.current = {
			url: m.url,
			mode: (m.mode as MonitorMode) || "page_content",
		};
		setBrandHeroIdx(0);
		setBrand(brandInfoFromMonitor(m.brand));
	}, []);

	const lookupBrand = useCallback(
		async (rawUrl?: string) => {
			const candidate = normalizeBrandLookupUrl(rawUrl ?? url, mode);
			if (!candidate) return;
			const orig = originalMonitor
				? normalizeBrandLookupUrl(originalMonitor.url, mode)
				: null;
			if (orig && candidate === orig && originalMonitor?.brand) {
				setBrandHeroIdx(0);
				setBrand(brandInfoFromMonitor(originalMonitor.brand));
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
				if (info.title && !nameRef.current.trim()) suggestRef.current(info.title);
			} catch {
				if (ac.signal.aborted || lookupSeqRef.current !== seq) return;
				if (orig && candidate === orig && originalMonitor?.brand) {
					setBrandHeroIdx(0);
					setBrand(brandInfoFromMonitor(originalMonitor.brand));
				} else {
					setBrand(null);
				}
			} finally {
				if (lookupSeqRef.current === seq) setBrandLoading(false);
			}
		},
		[url, mode, originalMonitor],
	);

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
				if (clearOnEmpty) setBrand(null);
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
	}, [url, lookupBrand, mode, clearOnEmpty]);

	return {
		brand,
		brandHeroIdx,
		setBrandHeroIdx,
		brandLoading,
		lookupBrand,
		seedFromMonitor,
	};
}
