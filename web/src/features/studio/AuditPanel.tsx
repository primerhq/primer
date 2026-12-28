import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { History, ScrollText } from "lucide-react";
import { apiPost } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import { EmptyState, Input, Skeleton } from "@/components/ui";
import { relativeTime } from "@/lib/time";
import type { WorkspaceSession } from "@/api/types";

// The audit tab: this workspace's sessions, with an instant client-side
// filter over the loaded page (no extra network per keystroke).
export function AuditPanel({ workspaceId }: { workspaceId: string }) {
  const [filter, setFilter] = useState("");
  const navigate = useNavigate();

  const sessions = useQuery({
    queryKey: queryKeys.auditSessions(workspaceId),
    queryFn: ({ signal }) =>
      apiPost<{ items: WorkspaceSession[] }>(
        "/sessions/find",
        {
          predicate: {
            kind: "predicate",
            left: { kind: "field", name: "workspace_id" },
            op: "=",
            right: { kind: "value", value: workspaceId },
          },
          page: { kind: "offset", offset: 0, length: 50 },
          order_by: [{ field: "created_at", direction: "desc" }],
        },
        { signal },
      ),
    refetchInterval: useFallbackPollMs(30_000),
  });

  const needle = filter.trim().toLowerCase();
  const items = (sessions.data?.items ?? []).filter((s) => {
    if (!needle) return true;
    const label = (s.name ?? s.id ?? "").toLowerCase();
    return (
      label.includes(needle) || (s.id ?? "").toLowerCase().includes(needle)
    );
  });

  return (
    <div className="flex flex-col gap-2 p-3">
      <Input
        value={filter}
        onChange={(e) => setFilter(e.target.value)}
        placeholder="Filter sessions..."
        aria-label="Filter sessions"
      />
      {sessions.isLoading ? (
        <div className="flex flex-col gap-2">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-2/3" />
        </div>
      ) : items.length === 0 ? (
        <EmptyState
          icon={History}
          heading={needle ? "No sessions match that filter" : "No sessions yet"}
          guidance={
            needle
              ? "Try a different name or session ID."
              : "Sessions started in this workspace will appear here."
          }
        />
      ) : (
        <ul className="flex flex-col gap-0.5">
          {items.map((s) => (
            <li key={s.id ?? ""} className="flex items-center gap-1">
              <button
                type="button"
                onClick={() =>
                  navigate(
                    `/studio/w/${encodeURIComponent(workspaceId)}/s/${encodeURIComponent(s.id ?? "")}`,
                  )
                }
                className="flex min-w-0 flex-1 flex-col gap-0.5 rounded-md px-2 py-1.5 text-left hover:bg-bg-hover"
              >
                <span className="truncate text-[13px] text-text">
                  {s.name ?? s.id}
                </span>
                <span className="flex items-center gap-2 text-[12px] text-text-muted">
                  <span>{s.status}</span>
                  <span className="tabular-nums">
                    {relativeTime(s.last_turn_at ?? s.created_at)}
                  </span>
                </span>
              </button>
              <button
                type="button"
                aria-label={`View audit log for ${s.name ?? s.id ?? "session"}`}
                onClick={() =>
                  navigate(
                    `/studio/w/${encodeURIComponent(workspaceId)}/audit/${encodeURIComponent(s.id ?? "")}`,
                  )
                }
                className="shrink-0 rounded-md p-1.5 text-text-muted hover:bg-bg-hover hover:text-text"
              >
                <ScrollText aria-hidden="true" size={14} />
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
