"use client";

import { useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { Button, Card } from "@/components/ui";
import { api, type MeResponse } from "@/lib/api";
import { switchWorkspace } from "@/lib/workspace";
import type { InvitePreview } from "@/lib/types";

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
        if (!cancelled) setError(e instanceof Error ? e.message : "Invite link is not available.");
      });
    api
      .me()
      .then((m) => { if (!cancelled) setMe(m); })
      .catch(() => { if (!cancelled) setMe(null); });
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
      setError(e instanceof Error ? e.message : "Could not accept invite.");
    } finally {
      setWorking(false);
    }
  }

  return (
    <div className="mx-auto mt-16 max-w-md px-4">
      <Link href="/" className="text-sm font-semibold tracking-tight text-[var(--primary)] hover:opacity-80">
        Web Observer
      </Link>

      {done ? (
        <Card className="mt-6 space-y-3 border-emerald-500/40">
          <p className="text-sm text-emerald-700 dark:text-emerald-300">✓ {done}</p>
          <p className="text-xs text-[var(--ink-subtle)]">Taking you to your dashboard…</p>
        </Card>
      ) : (
        <Card className="mt-6 space-y-4">
          <h1 className="text-lg font-semibold text-[var(--ink)]">
            {error ? "Invite unavailable" : `Join ${preview?.workspace_name ?? "this workspace"}?`}
          </h1>
          {error ? (
            <p className="text-sm text-rose-600 dark:text-rose-400">{error}</p>
          ) : !preview ? (
            <p className="text-sm text-[var(--ink-subtle)]">Loading…</p>
          ) : (
            <>
              <p className="text-sm text-[var(--ink-muted)]">
                You&apos;ll be added as <span className="font-medium">{preview.role}</span>.
              </p>
              {!me ? (
                <p className="text-xs text-[var(--ink-subtle)]">
                  You&apos;ll need to{" "}
                  <Link
                    className="text-[var(--primary)] underline"
                    href={`/sign-in?redirect_url=/invite/${encodeURIComponent(token)}`}
                  >
                    sign in
                  </Link>{" "}
                  first.
                </p>
              ) : null}
              <Button type="button" disabled={working} onClick={redeem} className="w-full">
                {working ? "Accepting…" : "Accept invite"}
              </Button>
            </>
          )}
        </Card>
      )}
    </div>
  );
}