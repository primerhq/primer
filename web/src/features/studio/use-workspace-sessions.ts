import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiPost } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import type { WorkspaceSession } from "@/api/types";

const PAGE_LENGTH = 50;

async function findSessions(
  wid: string,
  direction: "asc" | "desc",
  length: number,
  signal: AbortSignal,
): Promise<WorkspaceSession[]> {
  const page = await apiPost<{ items: WorkspaceSession[] }>(
    "/sessions/find",
    {
      predicate: {
        kind: "predicate",
        left: { kind: "field", name: "workspace_id" },
        op: "=",
        right: { kind: "value", value: wid },
      },
      page: { kind: "offset", offset: 0, length },
      order_by: [{ field: "created_at", direction }],
    },
    { signal },
  );
  return page.items;
}

// The recent sessions of one workspace, newest first: one page, kept fresh by
// SSE with the fallback poll. The last item is always the workspace's oldest
// session, its main one, also when the page is too short to reach it.
export function useWorkspaceSessions(wid: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.sessions(wid),
    queryFn: async ({ signal }) => {
      const items = await findSessions(wid, "desc", PAGE_LENGTH, signal);
      if (items.length < PAGE_LENGTH) return { items };
      const oldest = await findSessions(wid, "asc", 1, signal);
      const listed = new Set(items.map((s) => s.id));
      return { items: [...items, ...oldest.filter((s) => !listed.has(s.id))] };
    },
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
