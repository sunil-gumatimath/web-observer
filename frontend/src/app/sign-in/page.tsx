"use client";

import Link from "next/link";
import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { Logo } from "@/components/logo";
import { useSession } from "@/components/providers";
import { config } from "@/lib/config";

const ERROR_MESSAGES: Record<string, string> = {
  oauth_not_configured: "GitHub OAuth is not configured on this server yet.",
  oauth_denied: "GitHub sign-in was cancelled or denied.",
  invalid_state: "Your sign-in session expired or could not be verified. Please try again.",
  token_exchange_failed: "Could not complete sign-in with GitHub. Please try again.",
  profile_fetch_failed: "Could not read your GitHub profile. Please try again.",
  account_conflict: "That email is already linked to a different account.",
};

function sanitizeNext(raw: string | null): string {
  if (!raw) return "/dashboard";
  const trimmed = raw.trim();
  if (
    !trimmed.startsWith("/") ||
    trimmed.startsWith("//") ||
    trimmed.includes("\\") ||
    /[\u0000-\u001F\u007F]/.test(trimmed)
  ) {
    return "/dashboard";
  }
  try {
    const parsed = new URL(trimmed, "https://example.invalid");
    if (parsed.origin !== "https://example.invalid") return "/dashboard";
    return `${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch {
    return "/dashboard";
  }
}

function SignInCard() {
  const searchParams = useSearchParams();
  const { isLoaded, isSignedIn, githubOAuthEnabled } = useSession();
  const errorKey = searchParams.get("error") ?? "";
  const errorMessage = Object.hasOwn(ERROR_MESSAGES, errorKey) ? ERROR_MESSAGES[errorKey] : null;
  const nextPath = sanitizeNext(searchParams.get("next") ?? searchParams.get("redirect_url"));
  const githubLoginHref = `${config.apiBaseUrl}/api/v1/auth/github/login?next=${encodeURIComponent(nextPath)}`;

  return (
    <main
      id="main-content"
      className="relative flex min-h-screen flex-col items-center justify-center gap-8 overflow-hidden px-4 py-12"
    >
      <div className="relative z-10 text-center">
        <Link
          href="/"
          className="inline-flex items-center gap-2.5 tracking-tight text-[var(--fg)]"
        >
          <Logo iconSize={36} />
        </Link>
        <h1 className="mt-4 font-display text-2xl text-balance text-[var(--fg)]">
          Sign in to Web Observer
        </h1>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Use your GitHub account to manage workspaces and monitors
        </p>
      </div>

      <div className="relative z-10 w-full max-w-sm rounded-[14px] border border-[var(--hairline)] bg-[var(--surface-1)] p-6 shadow-sm">
        {errorMessage ? (
          <p
            role="alert"
            className="mb-4 rounded-[8px] border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300"
          >
            {errorMessage}
          </p>
        ) : null}

        {isLoaded && isSignedIn ? (
          <div className="space-y-3 text-center">
            <p className="text-sm text-[var(--ink-muted)]">You are already signed in.</p>
            <Link href={nextPath} className="btn-linear btn-linear-primary w-full justify-center">
              {nextPath !== "/dashboard" ? "Continue" : "Continue to dashboard"}
            </Link>
          </div>
        ) : isLoaded && !githubOAuthEnabled ? (
          <div className="space-y-3 text-center">
            <p className="text-sm text-[var(--ink-muted)]">
              {config.devModeEnabled
                ? "GitHub OAuth keys are not set yet. Running in dev internal-token mode."
                : "GitHub OAuth is not configured in this environment (missing GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET)."}
            </p>
            {config.devModeEnabled ? (
              <Link
                href="/dashboard"
                className="btn-linear btn-linear-primary w-full justify-center"
              >
                Go to dashboard
              </Link>
            ) : (
              <Link href="/" className="btn-linear btn-linear-secondary w-full justify-center">
                Back home
              </Link>
            )}
          </div>
        ) : (
          <a
            href={githubLoginHref}
            className="btn-linear btn-linear-primary flex w-full items-center justify-center gap-2.5"
          >
            <svg
              viewBox="0 0 24 24"
              className="h-4 w-4 fill-current"
              aria-hidden="true"
            >
              <path d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.53 1.032 1.53 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0 1 12 6.844a9.59 9.59 0 0 1 2.504.337c1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.02 10.02 0 0 0 22 12.017C22 6.484 17.522 2 12 2Z" />
            </svg>
            Continue with GitHub
          </a>
        )}
      </div>
    </main>
  );
}

export default function SignInPage() {
  return (
    <Suspense
      fallback={
        <main
          id="main-content"
          className="flex min-h-screen items-center justify-center text-sm text-[var(--muted)]"
        >
          Loading…
        </main>
      }
    >
      <SignInCard />
    </Suspense>
  );
}
