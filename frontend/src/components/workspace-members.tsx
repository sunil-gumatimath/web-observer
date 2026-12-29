"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Badge, Button, Card, ErrorBox, SectionTitle, Select, SuccessBox } from "@/components/ui";
import { ConfirmButton } from "@/components/confirm-dialog";
import { api } from "@/lib/api";
import { fetchCached, readCache, writeCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import type { WorkspaceMemberRow } from "@/lib/types";

const ROLES = ["owner", "admin", "member", "viewer"] as const;

export function WorkspaceMembers({ workspaceId }: { workspaceId: string }) {
  const initialMembers = workspaceId
    ? readCache<WorkspaceMemberRow[]>(cacheKeys.members(workspaceId))?.data
    : undefined;
  const [members, setMembers] = useState<WorkspaceMemberRow[]>(initialMembers ?? []);
  const [loading, setLoading] = useState(false);
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [removingId, setRemovingId] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const loadSeqRef = useRef(0);

  const [prevWorkspaceId, setPrevWorkspaceId] = useState(workspaceId);
  if (workspaceId !== prevWorkspaceId) {
    setPrevWorkspaceId(workspaceId);
    const nextCached = workspaceId
      ? readCache<WorkspaceMemberRow[]>(cacheKeys.members(workspaceId))?.data
      : undefined;
    setMembers(nextCached ?? []);
    setLoading(false);
    setUpdatingId(null);
    setRemovingId(null);
    setMsg(null);
    setErr(null);
  }

  const load = useCallback(async (force = false) => {
    if (!workspaceId) return;
    const seq = ++loadSeqRef.current;
    setLoading(true);
    try {
      const list = await fetchCached(
        cacheKeys.members(workspaceId),
        () => api.listMembers(workspaceId),
        { force, maxAgeMs: force ? 0 : 5_000 },
      );
      if (seq === loadSeqRef.current) setMembers(list);
    } catch (e) {
      if (seq === loadSeqRef.current) {
        setErr(e instanceof Error ? e.message : "Failed to load members");
      }
    } finally {
      if (seq === loadSeqRef.current) setLoading(false);
    }
  }, [workspaceId]);

  useEffect(() => {
    const seqRef = loadSeqRef;
    // Start after the current render commits; keeps the effect body free of
    // synchronous state updates while preserving the same fetch behaviour.
    queueMicrotask(() => {
      void load();
    });
    return () => {
      seqRef.current += 1;
    };
  }, [load]);

  async function handleRoleChange(userId: string, newRole: string) {
    setUpdatingId(userId);
    setErr(null);
    setMsg(null);
    try {
      const updated = await api.updateMemberRole(workspaceId, userId, newRole);
      const current = readCache<WorkspaceMemberRow[]>(cacheKeys.members(workspaceId))?.data ?? members;
      writeCache(
        cacheKeys.members(workspaceId),
        current.map((m) => (m.user_id === userId ? { ...m, role: updated.role } : m)),
      );
      setMembers((prev) =>
        prev.map((m) => (m.user_id === userId ? { ...m, role: updated.role } : m)),
      );
      setMsg(`Role updated to ${newRole}.`);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to update role");
    } finally {
      setUpdatingId(null);
    }
  }

  async function handleRemove(userId: string) {
    setRemovingId(userId);
    setErr(null);
    setMsg(null);
    try {
      await api.removeMember(workspaceId, userId);
      const current = readCache<WorkspaceMemberRow[]>(cacheKeys.members(workspaceId))?.data ?? members;
      writeCache(
        cacheKeys.members(workspaceId),
        current.filter((m) => m.user_id !== userId),
      );
      setMembers((prev) => prev.filter((m) => m.user_id !== userId));
      setMsg("Member removed from workspace.");
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to remove member");
      throw e;
    } finally {
      setRemovingId(null);
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <SectionTitle>Team members & roles</SectionTitle>
          <p className="text-xs text-[var(--ink-subtle)]">
            Manage existing workspace members and adjust their permission levels.
          </p>
        </div>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          disabled={loading}
          onClick={() => load(true)}
        >
          {loading ? "Refreshing…" : "Refresh"}
        </Button>
      </div>

      {err ? <ErrorBox message={err} /> : null}
      {msg ? <SuccessBox message={msg} /> : null}

      <Card className="space-y-3">
        {members.length === 0 ? (
          <p className="rounded-[8px] border border-dashed border-[var(--hairline-strong)] px-3 py-6 text-center text-sm text-[var(--ink-subtle)]">
            {loading ? "Loading members…" : "No members found."}
          </p>
        ) : (
          <div className="divide-y divide-[var(--border)]">
            {members.map((m) => (
              <div
                key={m.user_id}
                className="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-sm font-medium text-[var(--fg)]">
                      {m.email || "User"}
                    </span>
                    <Badge tone={m.role === "owner" ? "warn" : m.role === "admin" ? "info" : "neutral"}>
                      {m.role}
                    </Badge>
                  </div>
                  <p className="mt-0.5 truncate font-mono text-xs text-[var(--ink-subtle)]">
                    ID: {m.user_id}
                  </p>
                </div>

                <div className="flex items-center gap-2">
                  <div className="w-28">
                    <Select
                      name={`member_role_${m.user_id}`}
                      aria-label={`Role for ${m.email || m.user_id}`}
                      value={m.role}
                      disabled={updatingId === m.user_id}
                      onChange={(e) => handleRoleChange(m.user_id, e.target.value)}
                    >
                      {ROLES.map((r) => (
                        <option key={r} value={r}>
                          {r}
                        </option>
                      ))}
                    </Select>
                  </div>

                  <ConfirmButton
                    variant="danger"
                    size="sm"
                    busy={removingId === m.user_id}
                    confirmLabel="Remove"
                    title="Remove member?"
                    body={`Are you sure you want to remove ${m.email || "this member"} from the workspace?`}
                    onConfirm={() => handleRemove(m.user_id)}
                  >
                    Remove
                  </ConfirmButton>
                </div>
              </div>
            ))}
          </div>
        )}
      </Card>
    </div>
  );
}
