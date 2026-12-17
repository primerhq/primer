import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import type { PageResp, Workspace } from "@/api/types";

// The one read of the workspace list. SSE keeps it fresh while the stream
// is live; the fallback poll only runs when the stream is degraded.
export function useWorkspaces() {
  return useQuery({
    queryKey: queryKeys.workspaces,
    queryFn: ({ signal }) =>
      apiGet<PageResp<Workspace>>("/workspaces?limit=100", { signal }),
    refetchInterval: useFallbackPollMs(30_000),
  });
}
