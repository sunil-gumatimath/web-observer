export const config = {
  /**
   * Empty default keeps browser requests same-origin (`/api/v1/*`) via the
   * Next.js rewrite in `next.config.ts`, so HttpOnly `SameSite=Lax` session
   * cookies work reliably across localhost / 127.0.0.1 and single-origin deploys.
   */
  apiBaseUrl: (process.env.NEXT_PUBLIC_API_BASE_URL ?? "").replace(/\/+$/, ""),
  /** Server-side origin used by Next.js Server Components (`requireSession`). */
  serverApiBaseUrl: (
    process.env.API_PROXY_TARGET ??
    (process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8002")
  ).replace(/\/+$/, ""),
  /** Session cookie name (must match backend SESSION_COOKIE_NAME). */
  sessionCookieName: process.env.SESSION_COOKIE_NAME ?? "wo_session",
  internalToken:
    process.env.NODE_ENV !== "production"
      ? (process.env.NEXT_PUBLIC_INTERNAL_API_TOKEN ?? "dev-internal-token")
      : "",
  devWorkspaceId: process.env.NEXT_PUBLIC_DEV_WORKSPACE_ID ?? "",
  /**
   * Cloudflare Web Analytics beacon (free, cookie-less). Empty = the beacon
   * script is not rendered at all — no network call, no tracking.
   */
  cfBeaconToken: process.env.NEXT_PUBLIC_CF_BEACON_TOKEN ?? "",
  /**
   * Internal-token dev fallback is strictly gated on NODE_ENV !== "production"
   * and is bypassed automatically whenever GitHub OAuth is configured on the API.
   */
  devModeEnabled: process.env.NODE_ENV !== "production",
};
