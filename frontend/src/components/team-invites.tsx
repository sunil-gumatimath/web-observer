"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Badge, Button, Card, Input, Label, SectionTitle, Select } from "@/components/ui";
import { ConfirmButton } from "@/components/confirm-dialog";
import { api } from "@/lib/api";
import { fetchCached, readCache, writeCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import type { InviteRow } from "@/lib/types";
import { copyToClipboard } from "@/lib/use-copy-feedback";

const ROLES = ["member", "admin", "viewer"] as const;

export function TeamInvites({ workspaceId }: { workspaceId: string }) {
  const initialInvites = workspaceId
    ? readCache<InviteRow[]>(cacheKeys.invites(workspaceId))?.data
    : undefined;
  const [invites, setInvites] = useState<InviteRow[]>(initialInvites ?? []);
  const [role, setRole] = useState<string>("member");
  const [maxUses, setMaxUses] = useState("5");
  const [expiresDays, setExpiresDays] = useState("7");
  const [creating, setCreating] = useState(false);
  const [generated, setGenerated] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const loadSeqRef = useRef(0);

  const [prevWorkspaceId, setPrevWorkspaceId] = useState(workspaceId);
  if (workspaceId !== prevWorkspaceId) {
    setPrevWorkspaceId(workspaceId);
    const nextCached = workspaceId
      ? readCache<InviteRow[]>(cacheKeys.invites(workspaceId))?.data
      : undefined;
    setInvites(nextCached ?? []);
    setGenerated(null);
    setMsg(null);
    setErr(null);
    setCreating(false);
  }

  const load = useCallback((force = false) => {
    if (!workspaceId) return;
    const seq = ++loadSeqRef.current;
    fetchCached(
      cacheKeys.invites(workspaceId),
      () => api.listInvites(workspaceId),
      { force, maxAgeMs: force ? 0 : 5_000 },
    )
      .then((rows) => {
        if (seq === loadSeqRef.current) setInvites(rows);
      })
      .catch(() => {
        if (seq === loadSeqRef.current) setErr("Could not load invites.");
      });
  }, [workspaceId]);

  useEffect(() => {
    const seqRef = loadSeqRef;
    load();
    return () => {
      seqRef.current += 1;
    };
  }, [load]);

  async function create() {
    const parsedMaxUses = Number(maxUses);
    if (
      maxUses.trim() === "" ||
      !Number.isInteger(parsedMaxUses) ||
      parsedMaxUses < 1 ||
      parsedMaxUses > 100
    ) {
      setErr("Max uses must be a whole number between 1 and 100.");
      return;
    }
    const parsedExpiresDays = Number(expiresDays);
    if (
      expiresDays.trim() === "" ||
      !Number.isInteger(parsedExpiresDays) ||
      parsedExpiresDays < 1 ||
      parsedExpiresDays > 365
    ) {
      setErr("Expiry must be a whole number between 1 and 365 days.");
      return;
    }
    setCreating(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await api.createInvite(workspaceId, {
        role,
        max_uses: parsedMaxUses,
        expires_days: parsedExpiresDays,
      });
      setGenerated(`${window.location.origin}${r.url}`);
      setMsg("Share the link below. The full token is shown only once.");
      load(true);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to create invite");
    } finally {
      setCreating(false);
    }
  }

  async function revoke(id: string) {
    try {
      await api.revokeInvite(workspaceId, id);
      const current = readCache<InviteRow[]>(cacheKeys.invites(workspaceId))?.data ?? invites;
      writeCache(
        cacheKeys.invites(workspaceId),
        current.filter((r) => r.id !== id),
      );
      setInvites((rows) => rows.filter((r) => r.id !== id));
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to revoke invite");
      throw e;
    }
  }

  function copy() {
    if (!generated) return;
    void copyToClipboard(generated).then((ok) =>
      setMsg(ok ? "Copied to clipboard." : generated),
    );
  }

  return (
    <Card className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <SectionTitle>Team invite links</SectionTitle>
        <span className="text-xs text-[var(--ink-subtle)]">expiring · multi-use</span>
      </div>
      <p className="text-xs text-[var(--ink-subtle)]">
        Generate a link that lets teammates join this workspace. The token is hashed in our
        database and only shown once. Revoke anytime.
      </p>

      <div className="flex flex-wrap items-end gap-3">
        <div>
          <Label htmlFor="invite-role">Role</Label>
          <Select id="invite-role" name="invite_role" value={role} onChange={(e) => setRole(e.target.value)}>
            {ROLES.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </Select>
        </div>
        <div>
          <Label htmlFor="invite-max-uses">Max uses</Label>
          <Input
            id="invite-max-uses"
            name="max_uses"
            type="number"
            inputMode="numeric"
            min={1}
            max={100}
            value={maxUses}
            onChange={(e) => setMaxUses(e.target.value)}
            className="w-24"
          />
        </div>
        <div>
          <Label htmlFor="invite-expires-days">Expires (days)</Label>
          <Input
            id="invite-expires-days"
            name="expires_days"
            type="number"
            inputMode="numeric"
            min={1}
            max={365}
            value={expiresDays}
            onChange={(e) => setExpiresDays(e.target.value)}
            className="w-24"
          />
        </div>
        <Button type="button" variant="secondary" disabled={creating} onClick={create}>
          {creating ? "Generating…" : "Generate invite link"}
        </Button>
      </div>

      {generated ? (
        <div className="space-y-2 rounded-[8px] border border-[var(--primary)]/25 bg-[var(--surface-2)] p-3">
          <p className="break-all font-mono text-xs text-[var(--primary-hover)]">{generated}</p>
          <Button type="button" variant="ghost" size="sm" onClick={copy}>
            Copy link
          </Button>
        </div>
      ) : null}
      {msg ? <p className="text-sm text-[var(--semantic-success)]">{msg}</p> : null}
      {err ? <p className="text-sm text-[var(--danger)]">{err}</p> : null}

      <div className="space-y-2">
        {invites.length === 0 ? (
          <p className="rounded-[8px] border border-dashed border-[var(--hairline-strong)] px-3 py-5 text-center text-sm text-[var(--ink-subtle)]">
            No invite links yet.
          </p>
        ) : (
          invites.map((inv) => (
            <div
              key={inv.id}
              className="flex flex-wrap items-center justify-between gap-3 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3.5 py-2.5"
            >
              <div className="flex flex-wrap items-center gap-2 text-sm">
                <Badge tone="neutral">{inv.role}</Badge>
                <span className="text-[var(--ink-muted)]">
                  {inv.use_count}/{inv.max_uses} used
                </span>
                <span className="text-xs text-[var(--ink-subtle)] font-mono">{inv.token_prefix}…</span>
              </div>
              <ConfirmButton
                variant="ghost"
                size="sm"
                confirmLabel="Revoke"
                title="Revoke invite link?"
                body="Anyone with this link will no longer be able to join the workspace."
                onConfirm={() => revoke(inv.id)}
              >
                Revoke
              </ConfirmButton>
            </div>
          ))
        )}
      </div>
    </Card>
  );
}
