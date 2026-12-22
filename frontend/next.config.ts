import type { NextConfig } from "next";
import { PHASE_PRODUCTION_BUILD } from "next/constants";

export function validateBuildEnv(phase: string): void {
  const publicInternalToken = (process.env.NEXT_PUBLIC_INTERNAL_API_TOKEN ?? "").trim();
  const isProdBuild = phase === PHASE_PRODUCTION_BUILD || process.env.NODE_ENV === "production";
  if (isProdBuild && publicInternalToken && publicInternalToken !== "dev-internal-token") {
    throw new Error(
      "Refusing production build with a non-placeholder NEXT_PUBLIC_INTERNAL_API_TOKEN: " +
        "NEXT_PUBLIC_* values are inlined into the browser bundle.",
    );
  }
}

export default function createNextConfig(phase: string): NextConfig {
  validateBuildEnv(phase);
  const apiProxyTarget = (
    process.env.API_PROXY_TARGET ||
    process.env.NEXT_PUBLIC_API_BASE_URL ||
    "http://127.0.0.1:8002"
  ).replace(/\/+$/, "");

  return {
    // Silence multi-lockfile root inference when a parent package-lock exists
    turbopack: {
      root: process.cwd(),
    },
    // Allow loading dev resources (fonts, static chunks) when the app is opened
    // via 127.0.0.1 instead of localhost — otherwise Next blocks them and the
    // page appears to hang while loading.
    allowedDevOrigins: ["127.0.0.1", "localhost"],
    // Proxy /api/v1/* through Next.js so HttpOnly SameSite=Lax GitHub OAuth
    // session cookies stay strictly first-party in both dev and single-origin deploys.
    async rewrites() {
      return [
        {
          source: "/api/v1/:path*",
          destination: `${apiProxyTarget}/api/v1/:path*`,
        },
        {
          source: "/health",
          destination: `${apiProxyTarget}/health`,
        },
      ];
    },
    async headers() {
      const securityHeaders = [
        { key: "X-Content-Type-Options", value: "nosniff" },
        { key: "X-Frame-Options", value: "DENY" },
        { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
        { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
      ];
      return [
        {
          source: "/(.*)",
          headers: securityHeaders,
        },
        {
          source: "/share/:path*",
          headers: [
            ...securityHeaders,
            { key: "Referrer-Policy", value: "no-referrer" },
            { key: "X-Robots-Tag", value: "noindex, nofollow" },
          ],
        },
        {
          source: "/invite/:path*",
          headers: [
            ...securityHeaders,
            { key: "Referrer-Policy", value: "no-referrer" },
            { key: "X-Robots-Tag", value: "noindex, nofollow" },
          ],
        },
      ];
    },
  };
}
