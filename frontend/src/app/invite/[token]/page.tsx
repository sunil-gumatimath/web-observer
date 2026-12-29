"use client";

import { useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { useSession } from "@/components/providers";
import { Button, Card } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { config } from "@/lib/config";
import { switchWorkspace } from "@/lib/workspace";
import type { InvitePreview } from "@/lib/types";

function friendlyInviteError(err: unknown): string {
  if (err instanceof ApiError && (err.status === 404 || err.status === 410)) {
    return "This invite link is invalid, expired, or has already been used.";
  }
  return "Unable to load this invite right now. Please try again later.";
}

function friendlyRedeemError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) {
      return "Please sign in to accept this invite.";
    }
    if (err.status === 404 || err.status === 410) {
      return "This invite link is invalid, expired, or has already been used.";
    }
    if (
      typeof err.body === "object" &&
      err.body !== null &&
      "detail" in err.body &&
      typeof (err.body as { detail: unknown }).detail === "string"
    ) {
      return (err.body as { detail: string }).detail;
    }
  }
  return "Could not accept invite. Please try again.";
}

export default function InvitePage() {
  const params = useParams<{ token: string }>();
  const token = params?.token ?? "";
  return <InvitePageInner key={token} token={token} />;
}

function InvitePageInner({ token }: { token: string }) {
  const router = useRouter();
  const { isLoaded, isSignedIn, githubOAuthEnabled } = useSession();
  const [preview, setPreview] = useState<InvitePreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  const [done, setDone] = useState<string | null>(null);
  const redirectTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (redirectTimerRef.current != null) {
        window.clearTimeout(redirectTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    api
      .previewInvite(token)
      .then((p) => { if (!cancelled) setPreview(p); })
      .catch((e) => {
        if (!cancelled) setError(friendlyInviteError(e));
      });
    return () => {
      cancelled = true;
    };
  }, [token]);

  async function redeem() {
    setWorking(true);
    setError(null);
    try {
      const r = await api.redeemInvite(token);
      setDone(r.message);
      switchWorkspace(r.workspace_id);
      redirectTimerRef.current = window.setTimeout(() => router.push("/dashboard"), 900);
    } catch (e) {
      setError(friendlyRedeemError(e));
    } finally {
      setWorking(false);
    }
  }

  const devBypass = config.devModeEnabled && !githubOAuthEnabled;
  const canAccept = isSignedIn || devBypass;
  const effectiveError = !token
    ? "This invite link is invalid, expired, or has already been used."
    : error;

  return (
    <main id="main-content" className="mx-auto mt-16 max-w-md px-4">
      <Link href="/" className="text-sm font-semibold tracking-tight text-[var(--primary)] hover:opacity-80">
        Web Observer
      </Link>

      {done ? (
        <Card className="mt-6 space-y-3 border-emerald-500/40" aria-live="polite">
          <p className="text-sm text-emerald-700 dark:text-emerald-300">
            <span aria-hidden="true">✓</span> {done}
          </p>
          <p className="text-xs text-[var(--ink-subtle)]">Taking you to your dashboard…</p>
        </Card>
      ) : (
        <Card className="mt-6 space-y-4">
          <h1 className="text-lg font-semibold text-balance text-[var(--ink)]">
            {effectiveError ? "Invite unavailable" : `Join ${preview?.workspace_name ?? "this workspace"}?`}
          </h1>
          {effectiveError ? (
            <p className="text-sm text-rose-600 dark:text-rose-400" aria-live="polite">{effectiveError}</p>
          ) : !preview ? (
            <p className="text-sm text-[var(--ink-subtle)]" aria-live="polite">Loading…</p>
          ) : (
            <>
              <p className="text-sm text-[var(--ink-muted)]">
                You&apos;ll be added as <span className="font-medium">{preview.role}</span>.
              </p>
              {!isLoaded ? (
                <p className="text-sm text-[var(--ink-subtle)]">Checking session…</p>
              ) : !canAccept ? (
                <div className="space-y-3">
                  <p className="text-xs text-[var(--ink-subtle)]">
                    {githubOAuthEnabled
                      ? "You’ll need to sign in with GitHub before accepting this invite."
                      : "GitHub OAuth is not configured in this environment yet."}
                  </p>
                  {githubOAuthEnabled ? (
                    <Link
                      className="btn-linear btn-linear-primary w-full justify-center"
                      href={`/sign-in?next=${encodeURIComponent(`/invite/${token}`)}`}
                    >
                      Sign in with GitHub
                    </Link>
                  ) : null}
                </div>
              ) : (
                <Button type="button" disabled={working} onClick={redeem} className="w-full">
                  {working ? "Accepting…" : "Accept invite"}
                </Button>
              )}
            </>
          )}
        </Card>
      )}
    </main>
  );
}
