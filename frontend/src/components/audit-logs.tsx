"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Badge, Button, Card, ErrorBox, SectionTitle } from "@/components/ui";
import { api } from "@/lib/api";
import { fetchCached, readCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import type { AuditLogRow } from "@/lib/types";

export function AuditLogsPanel({ workspaceId }: { workspaceId: string }) {
  const initialLogs = workspaceId
    ? readCache<AuditLogRow[]>(cacheKeys.auditLogs(workspaceId))?.data
    : undefined;
  const [logs, setLogs] = useState<AuditLogRow[]>(initialLogs ?? []);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const loadSeqRef = useRef(0);

  const [prevWorkspaceId, setPrevWorkspaceId] = useState(workspaceId);
  if (workspaceId !== prevWorkspaceId) {
    setPrevWorkspaceId(workspaceId);
    const nextCached = workspaceId
      ? readCache<AuditLogRow[]>(cacheKeys.auditLogs(workspaceId))?.data
      : undefined;
    setLogs(nextCached ?? []);
    setErr(null);
    setLoading(false);
  }

  const load = useCallback(async (force = false) => {
    if (!workspaceId) return;
    const seq = ++loadSeqRef.current;
    setLoading(true);
    setErr(null);
    try {
      const list = await fetchCached(
        cacheKeys.auditLogs(workspaceId),
        () => api.listAuditLogs(workspaceId, { limit: 100 }),
        { force, maxAgeMs: force ? 0 : 5_000 },
      );
      if (seq === loadSeqRef.current) setLogs(list);
    } catch (e) {
      if (seq === loadSeqRef.current) {
        setErr(e instanceof Error ? e.message : "Failed to load audit logs");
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

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <SectionTitle>Workspace audit logs</SectionTitle>
          <p className="text-xs text-[var(--ink-subtle)]">
            Immutable audit record of administrative, auth, and monitor events.
          </p>
        </div>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          disabled={loading}
          onClick={() => load(true)}
        >
          {loading ? "Loading…" : "Refresh"}
        </Button>
      </div>

      {err ? <ErrorBox message={err} /> : null}

      <Card className="space-y-3">
        {logs.length === 0 ? (
          <p className="rounded-[8px] border border-dashed border-[var(--hairline-strong)] px-3 py-6 text-center text-sm text-[var(--ink-subtle)]">
            {loading ? "Loading audit logs…" : "No audit entries recorded yet."}
          </p>
        ) : (
          <div className="divide-y divide-[var(--border)]">
            {logs.map((log) => (
              <div
                key={log.id}
                style={{ contentVisibility: "auto", containIntrinsicSize: "0 56px" }}
                className="flex flex-wrap items-start justify-between gap-3 py-3 first:pt-0 last:pb-0"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone="info">{log.action}</Badge>
                    <span className="text-xs font-medium text-[var(--ink)]">
                      {log.resource_type}
                      {log.resource_id ? ` #${log.resource_id.slice(0, 8)}` : ""}
                    </span>
                    {log.actor_email ? (
                      <span className="text-xs text-[var(--ink-subtle)]">
                        by {log.actor_email}
                      </span>
                    ) : null}
                  </div>
                  {log.meta && Object.keys(log.meta).length > 0 ? (
                    <pre className="mt-1.5 max-w-full overflow-x-auto rounded-[6px] border border-[var(--hairline)] bg-[var(--surface-3)] p-2 font-mono text-xs text-[var(--ink)]">
                      {JSON.stringify(log.meta, null, 2)}
                    </pre>
                  ) : null}
                </div>
                <div className="text-right text-xs tabular-nums text-[var(--ink-subtle)]" suppressHydrationWarning>
                  {new Intl.DateTimeFormat(undefined, {
                    dateStyle: "medium",
                    timeStyle: "short",
                  }).format(new Date(log.created_at))}
                </div>
              </div>
            ))}
          </div>
        )}
      </Card>
    </div>
  );
}
