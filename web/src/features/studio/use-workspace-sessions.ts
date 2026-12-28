import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiGet, apiPost } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import type { SessionTree, WorkspaceSession } from "@/api/types";

// The session trees the workspace takes part in, which the left rail draws.
export function useSessionTree(wid: string) {
  return useQuery({
    queryKey: queryKeys.sessionTree(wid),
    queryFn: ({ signal }) =>
      apiGet<SessionTree>(
        `/workspaces/${encodeURIComponent(wid)}/session_tree`,
        { signal },
      ),
    refetchInterval: useFallbackPollMs(15_000),
  });
}

// The recent sessions of one workspace: one page, kept fresh by SSE with the
// fallback poll. The to-do lists name holders by it.
export function useWorkspaceSessions(wid: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.recentSessions(wid),
    queryFn: ({ signal }) =>
      apiPost<{ items: WorkspaceSession[] }>(
        "/sessions/find",
        {
          predicate: {
            kind: "predicate",
            left: { kind: "field", name: "workspace_id" },
            op: "=",
            right: { kind: "value", value: wid },
          },
          page: { kind: "offset", offset: 0, length: 30 },
          order_by: [{ field: "created_at", direction: "desc" }],
        },
        { signal },
      ),
    refetchInterval: useFallbackPollMs(15_000),
    enabled,
  });
}

// Session id to session name, for the sessions of that page that have one.
export function useSessionNames(
  wid: string,
  enabled: boolean,
): ReadonlyMap<string, string> {
  const items = useWorkspaceSessions(wid, enabled).data?.items;
  return useMemo(
    () =>
      new Map(
        (items ?? []).flatMap((s) =>
          s.id && s.name ? [[s.id, s.name] as const] : [],
        ),
      ),
    [items],
  );
}
