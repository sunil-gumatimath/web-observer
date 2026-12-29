import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import type { MeResponse } from "@/lib/api";
import { config } from "@/lib/config";

type AuthStatusPayload = {
  github_oauth_enabled?: boolean;
};

async function fetchBackendAuthStatus(): Promise<boolean> {
  try {
    const res = await fetch(`${config.serverApiBaseUrl}/api/v1/auth/status`, {
      cache: "no-store",
    });
    if (!res.ok) return true;
    const data = (await res.json()) as AuthStatusPayload;
    return Boolean(data.github_oauth_enabled);
  } catch {
    // Fail closed when the backend cannot be reached in production.
    return !config.devModeEnabled;
  }
}

/**
 * Server-side session gate for authenticated routes.
 *
 * Reads the opaque session cookie from Next.js request headers and verifies it
 * against the backend `/api/v1/me` endpoint.
 *
 * - In production, always fails closed and redirects unauthenticated visitors to `/sign-in`.
 * - In development, allows internal-token dev mode only while GitHub OAuth is
 *   not yet configured on the backend; once GitHub credentials are added,
 *   sessions are enforced automatically.
 */
export async function getServerSession(): Promise<MeResponse | null> {
  const cookieStore = await cookies();
  const sessionCookie = cookieStore.get(config.sessionCookieName)?.value;

  if (!sessionCookie) {
    if (config.devModeEnabled) {
      const githubEnabled = await fetchBackendAuthStatus();
      if (!githubEnabled) return null;
    }
    redirect("/sign-in");
  }

  let res: Response;
  if (!/^wos_[A-Za-z0-9_-]{1,256}$/.test(sessionCookie)) {
    redirect("/sign-in");
  }
  try {
    res = await fetch(`${config.serverApiBaseUrl}/api/v1/me`, {
      headers: {
        Cookie: `${config.sessionCookieName}=${sessionCookie}`,
      },
      cache: "no-store",
      signal: AbortSignal.timeout(10_000),
    });
  } catch {
    if (config.devModeEnabled) return null;
    redirect("/sign-in");
  }

  if (!res.ok) {
    if (config.devModeEnabled) {
      const githubEnabled = await fetchBackendAuthStatus();
      if (!githubEnabled) return null;
    }
    redirect("/sign-in");
  }

  try {
    const data: unknown = await res.json();
    if (
      data &&
      typeof data === "object" &&
      !Array.isArray(data) &&
      Array.isArray((data as { workspaces?: unknown }).workspaces)
    ) {
      return data as MeResponse;
    }
  } catch {
    // Fall through to invalid-session handling below.
  }
  if (config.devModeEnabled) {
    const githubEnabled = await fetchBackendAuthStatus();
    if (!githubEnabled) return null;
  }
  redirect("/sign-in");
}

export async function requireSession(): Promise<void> {
  await getServerSession();
}
