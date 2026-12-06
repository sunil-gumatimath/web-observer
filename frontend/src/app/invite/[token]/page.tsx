"use client";

import { useAuth } from "@clerk/nextjs";
import { useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { Button, Card } from "@/components/ui";
import { api, ApiError, type MeResponse } from "@/lib/api";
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

function ClerkInviteSession({ onMe }: { onMe: (me: MeResponse | null) => void }) {
  const { isLoaded, isSignedIn } = useAuth();

  useEffect(() => {
    if (!isLoaded) return;
    if (!isSignedIn) {
      onMe(null);
      return;
    }
    let cancelled = false;
    api
      .me()
      .then((m) => { if (!cancelled) onMe(m); })
      .catch(() => { if (!cancelled) onMe(null); });
    return () => {
      cancelled = true;
    };
  }, [isLoaded, isSignedIn, onMe]);

  return null;
}

export default function InvitePage() {
  const params = useParams<{ token: string }>();
  const token = params?.token ?? "";
  const router = useRouter();
  const [preview, setPreview] = useState<InvitePreview | null>(null);
  const [me, setMe] = useState<MeResponse | null>(null);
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
    if (!config.clerkEnabled && config.devModeEnabled) {
      api
        .me()
        .then((m) => { if (!cancelled) setMe(m); })
        .catch(() => { if (!cancelled) setMe(null); });
    }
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

  return (
    <main id="main-content" className="mx-auto mt-16 max-w-md px-4">
      {config.clerkEnabled ? <ClerkInviteSession onMe={setMe} /> : null}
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
            {error ? "Invite unavailable" : `Join ${preview?.workspace_name ?? "this workspace"}?`}
          </h1>
          {error ? (
            <p className="text-sm text-rose-600 dark:text-rose-400" aria-live="polite">{error}</p>
          ) : !preview ? (
            <p className="text-sm text-[var(--ink-subtle)]" aria-live="polite">Loading…</p>
          ) : (
            <>
              <p className="text-sm text-[var(--ink-muted)]">
                You&apos;ll be added as <span className="font-medium">{preview.role}</span>.
              </p>
              {!me ? (
                <div className="space-y-3">
                  <p className="text-xs text-[var(--ink-subtle)]">
                    {config.clerkEnabled || config.devModeEnabled
                      ? "You’ll need to sign in before accepting this invite."
                      : "Authentication is not configured in this environment."}
                  </p>
                  {config.clerkEnabled ? (
                    <Link
                      className="btn-linear btn-linear-primary w-full"
                      href={`/sign-in?redirect_url=/invite/${encodeURIComponent(token)}`}
                    >
                      Sign in to accept invite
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