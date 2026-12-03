/**
 * Cloudflare Browser Rendering failover for Web Observer (Phase 7).
 *
 * Free-tier edge Chromium used ONLY as a failover: the backend runs local
 * Playwright as primary and calls this Worker when a local browser fetch
 * actually failed. Free quota is ~10 min of browser time per UTC day, so
 * never wire this as the primary path.
 *
 * Contract:
 *   POST / JSON  { url, timeout_ms? }
 *   Header       X-CF-Failover-Token: <SHARED_TOKEN secret binding>
 *   200 -> { status_code, final_url, html }
 *   4xx/5xx -> { error }
 * The caller enforces SSRF validation on `url` and on `final_url`, size caps,
 * and bot-challenge detection after the response arrives.
 */
import { timingSafeEqual } from "node:crypto";
import puppeteer from "@cloudflare/puppeteer";

const SECRET_HEADER = "X-CF-Failover-Token";

const BLOCKED_HOSTNAMES = new Set([
  "localhost",
  "metadata",
  "metadata.google.internal",
  "metadata.goog",
]);

function isBlockedIpv4Bytes(a, b, c, d) {
  if (a === 0) return true; // 0.0.0.0/8
  if (a === 10) return true; // 10.0.0.0/8
  if (a === 100 && b >= 64 && b <= 127) return true; // 100.64.0.0/10 (CGNAT)
  if (a === 127) return true; // 127.0.0.0/8
  if (a === 169 && b === 254) return true; // 169.254.0.0/16 (link-local & cloud metadata)
  if (a === 172 && b >= 16 && b <= 31) return true; // 172.16.0.0/12
  if (a === 192 && b === 0 && c === 0) return true; // 192.0.0.0/24
  if (a === 192 && b === 168) return true; // 192.168.0.0/16
  if (a === 198 && (b === 18 || b === 19)) return true; // 198.18.0.0/15
  if (a >= 224) return true; // multicast & reserved (224.0.0.0/4+)
  return false;
}

function parseIpv4(host) {
  const parts = host.split(".");
  if (parts.length !== 4) return null;
  const nums = [];
  for (const p of parts) {
    if (!/^\d{1,3}$/.test(p)) return null;
    const n = Number(p);
    if (n < 0 || n > 255) return null;
    nums.push(n);
  }
  return nums;
}

function parseIpv6Groups(host) {
  const clean = host.startsWith("[") && host.endsWith("]") ? host.slice(1, -1) : host;
  const zoneIdx = clean.indexOf("%");
  const addr = zoneIdx === -1 ? clean : clean.slice(0, zoneIdx);
  if (!addr.includes(":")) return null;
  const halves = addr.split("::");
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  if (halves.length === 1 && left.length !== 8) return null;
  const missing = 8 - (left.length + right.length);
  if (halves.length === 2 && missing < 0) return null;
  const rawGroups = halves.length === 2 ? [...left, ...Array(missing).fill("0"), ...right] : left;
  if (rawGroups.length !== 8) return null;
  const groups = [];
  for (const g of rawGroups) {
    if (!/^[0-9a-fA-F]{1,4}$/.test(g)) return null;
    groups.push(parseInt(g, 16));
  }
  return groups;
}

function isBlockedIpv6(groups) {
  const [g0, g1, g2, g3, g4, g5, g6, g7] = groups;
  const firstSixZero = g0 === 0 && g1 === 0 && g2 === 0 && g3 === 0 && g4 === 0 && g5 === 0;
  if (firstSixZero) return true; // ::/96 (covers ::, ::1, deprecated IPv4-compatible)
  // ::ffff:0:0/96 (IPv4-mapped) -> validate embedded IPv4
  if (g0 === 0 && g1 === 0 && g2 === 0 && g3 === 0 && g4 === 0 && g5 === 0xffff) {
    return isBlockedIpv4Bytes((g6 >> 8) & 0xff, g6 & 0xff, (g7 >> 8) & 0xff, g7 & 0xff);
  }
  if (g0 === 0x0064 && g1 === 0xff9b && g2 === 0 && g3 === 0 && g4 === 0 && g5 === 0) return true; // 64:ff9b::/96
  if (g0 === 0x0064 && g1 === 0xff9b && g2 === 0x0001) return true; // 64:ff9b:1::/48
  if (g0 === 0x0100 && g1 === 0 && g2 === 0 && g3 === 0) return true; // 100::/64
  if (g0 === 0x2001 && g1 === 0x0db8) return true; // 2001:db8::/32
  if ((g0 & 0xfe00) === 0xfc00) return true; // fc00::/7 (ULA)
  if ((g0 & 0xffc0) === 0xfe80) return true; // fe80::/10 (link-local)
  if ((g0 & 0xff00) === 0xff00) return true; // ff00::/8 (multicast)
  return false;
}

export function isSsrfBlockedUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(String(rawUrl || ""));
  } catch {
    return true;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return true;
  if (parsed.username || parsed.password) return true;
  const host = parsed.hostname.toLowerCase().replace(/\.+$/, "");
  if (!host) return true;
  if (
    BLOCKED_HOSTNAMES.has(host) ||
    host.endsWith(".localhost") ||
    host.endsWith(".local") ||
    host.endsWith(".internal")
  ) {
    return true;
  }
  const ipv4 = parseIpv4(host);
  if (ipv4) return isBlockedIpv4Bytes(ipv4[0], ipv4[1], ipv4[2], ipv4[3]);
  const ipv6 = parseIpv6Groups(host);
  if (ipv6) return isBlockedIpv6(ipv6);
  return false;
}

/**
 * Compare two strings in constant time over fixed-length SHA-256 digests so
 * differing lengths neither throw nor leak secret length.
 */
async function constantTimeEqual(a, b) {
  const encoder = new TextEncoder();
  const [digestA, digestB] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(a)),
    crypto.subtle.digest("SHA-256", encoder.encode(b)),
  ]);
  const bufA = new Uint8Array(digestA);
  const bufB = new Uint8Array(digestB);
  if (typeof crypto.subtle?.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(bufA, bufB);
  }
  return timingSafeEqual(bufA, bufB);
}

export default {
  async fetch(request, env) {
    // Fail closed: without a configured secret the comparison below would
    // accept every request ("" !== "" is false) and let anyone burn the
    // ~10 min/day edge-browser quota.
    if (!env.SHARED_TOKEN) {
      return Response.json({ error: "worker misconfigured: SHARED_TOKEN missing" }, { status: 503 });
    }
    if (request.method !== "POST") {
      return Response.json({ error: "method not allowed" }, { status: 405 });
    }
    const providedToken = request.headers.get(SECRET_HEADER) || "";
    if (!(await constantTimeEqual(providedToken, String(env.SHARED_TOKEN)))) {
      return Response.json({ error: "unauthorized" }, { status: 401 });
    }
    let body;
    try {
      body = await request.json();
    } catch {
      return Response.json({ error: "invalid json" }, { status: 400 });
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return Response.json({ error: "invalid json" }, { status: 400 });
    }
    const url = String(body.url || "");
    // Workers free tier browser timeout is 60s; stay under it.
    const timeoutMs = Math.min(Math.max(Number(body.timeout_ms) || 30000, 5000), 55000);
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      return Response.json({ error: "invalid url" }, { status: 400 });
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return Response.json({ error: "unsupported scheme" }, { status: 400 });
    }
    if (isSsrfBlockedUrl(parsed.toString())) {
      return Response.json({ error: "blocked url" }, { status: 400 });
    }
    let browser;
    try {
      // The BROWSER binding is a Fetcher: it must be passed to Puppeteer,
      // it has no launch() of its own.
      browser = await puppeteer.launch(env.BROWSER);
      const page = await browser.newPage();
      try {
        const resp = await page.goto(parsed.toString(), {
          waitUntil: "networkidle2",
          timeout: timeoutMs,
        });
        const finalUrl = page.url();
        if (isSsrfBlockedUrl(finalUrl)) {
          return Response.json({ error: "blocked final_url" }, { status: 400 });
        }
        const rawHtml = await page.content();
        const MAX_HTML_CHARS = 5 * 1024 * 1024;
        const html = rawHtml.length > MAX_HTML_CHARS ? rawHtml.slice(0, MAX_HTML_CHARS) : rawHtml;
        return Response.json({
          status_code: resp ? resp.status() : 200,
          final_url: finalUrl,
          html: html,
        });
      } finally {
        await page.close().catch(() => {});
      }
    } catch (err) {
      const message = err && err.message ? err.message : String(err);
      return Response.json({ error: message }, { status: 502 });
    } finally {
      if (browser) {
        await browser.close().catch(() => {});
      }
    }
  },
};
