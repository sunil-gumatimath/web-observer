"use client";

import Link from "next/link";
import { type ReactNode } from "react";
import { useSession } from "@/components/providers";
import { buttonClass, Card, Spinner } from "@/components/ui";
import { config } from "@/lib/config";

/**
 * Prevents app pages from firing unauthenticated API requests before the
 * session cookie check finishes or when the visitor is signed out.
 */
export function RequireAuth({ children }: { children: ReactNode }) {
  const { isLoaded, isSignedIn, githubOAuthEnabled } = useSession();

  if (!isLoaded) {
    return <Spinner label="Checking session…" />;
  }

  // Dev mode without GitHub OAuth configured: pages use X-Internal-Token.
  if (config.devModeEnabled && !githubOAuthEnabled) {
    return <>{children}</>;
  }

  if (!isSignedIn) {
    return <SignInRequiredCard githubOAuthEnabled={githubOAuthEnabled} />;
  }

  return <>{children}</>;
}

function SignInRequiredCard({ githubOAuthEnabled }: { githubOAuthEnabled: boolean }) {
  return (
    <Card className="mx-auto max-w-lg p-6">
      <h1 className="text-lg font-semibold text-[var(--fg)]">Sign in required</h1>
      <p className="mt-2 text-sm text-[var(--ink-muted)]">
        {githubOAuthEnabled
          ? "Sign in with your GitHub account to load workspaces and monitors."
          : "GitHub OAuth is not configured on the server yet. Add GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET to enable sign-in."}
      </p>
      <div className="mt-4 flex flex-wrap gap-2">
        <Link href="/sign-in" className={buttonClass()}>
          Sign in with GitHub
        </Link>
        <Link href="/" className={buttonClass({ variant: "secondary" })}>
          Back home
        </Link>
      </div>
    </Card>
  );
}
