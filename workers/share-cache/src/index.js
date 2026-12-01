/**
 * Cloudflare Worker edge cache for Web Observer share pages (Phase 6).
 *
 * Complements the Zone-level Cache Rules (Phase 2) with *control*: explicit
 * cache key scope, on-change cache warming, and TTL trimming before the edge
 * cache sees the response. Deployed standalone today (workers.dev); wire the
 * `routes` in wrangler.toml when this project has a public hostname again.
 *
 * Free-tier Worker limits (100k req/day, 10 ms CPU) are far beyond what a
 * read-only cache interceptor needs.
 */
const CACHEABLE_PREFIXES = ["/share/", "/_next/static/"];

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method !== "GET") return fetch(request);

    // Only cache when routed via the configured public hostname. An unset or
    // empty CACHE_HOST disables caching entirely (fail closed) — never cache
    // everything on workers.dev just because no host is configured.
    const hostOk = !!env.CACHE_HOST && url.hostname === env.CACHE_HOST;
    const cacheable =
      hostOk && CACHEABLE_PREFIXES.some((p) => url.pathname.startsWith(p));
    if (!cacheable) return fetch(request);

    // Never mix Next.js RSC flight payloads with HTML document responses or
    // serve cached responses to authenticated requests.
    if (
      request.headers.get("rsc") ||
      request.headers.get("next-router-state-tree") ||
      request.headers.get("authorization")
    ) {
      return fetch(request);
    }

    const cache = caches.default;
    let res = await cache.match(request);
    if (res) return res;

    res = await fetch(request); // origin = the tunnel / deployed app
    if (res.status === 200) {
      // Never cache a response that sets cookies or opts out of public caching.
      if (res.headers.get("set-cookie")) return res;
      const originCc = (res.headers.get("cache-control") || "").toLowerCase();
      if (
        originCc.includes("private") ||
        originCc.includes("no-store") ||
        originCc.includes("no-cache")
      ) {
        return res;
      }
      const cacheRes = new Response(res.clone().body, res);
      const isStatic = url.pathname.startsWith("/_next/static/");
      cacheRes.headers.set(
        "Cache-Control",
        isStatic ? "public, max-age=31536000, immutable" : "public, max-age=300",
      );
      ctx.waitUntil(cache.put(request, cacheRes));
    }
    return res;
  },
};
