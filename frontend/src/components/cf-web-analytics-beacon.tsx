"use client";

import Script from "next/script";
import { useSyncExternalStore } from "react";

const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);

function subscribeNoop() {
  return () => undefined;
}

function getShouldLoadBeacon() {
  if (LOCAL_HOSTS.has(window.location.hostname.toLowerCase())) return false;
  const path = window.location.pathname || "";
  if (path.startsWith("/share/") || path.startsWith("/invite/")) return false;
  return true;
}

function getServerShouldLoadBeacon() {
  return false;
}

/**
 * Cloudflare Web Analytics beacon — free, cookie-less, no individual-visitor
 * tracking (see docs/guides/cloudflare-free-features.md §3).
 *
 * Renders nothing when no beacon token is configured or when running on
 * localhost/127.0.0.1, so local dev never emits CORS beacon errors.
 */
export function CfWebAnalyticsBeacon({ token }: { token: string }) {
  const shouldLoad = useSyncExternalStore(
    subscribeNoop,
    getShouldLoadBeacon,
    getServerShouldLoadBeacon,
  );
  if (!token || !shouldLoad) return null;
  return (
    <Script
      id="cf-web-analytics-beacon"
      src="https://static.cloudflareinsights.com/beacon.min.js"
      data-cf-beacon={JSON.stringify({ token })}
      strategy="lazyOnload"
    />
  );
}
