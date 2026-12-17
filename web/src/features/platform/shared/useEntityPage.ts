import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import type { PageResp } from "@/api/types";

export interface UseEntityPageOptions {
  /** Base list path, e.g. "/llm_providers". */
  path: string;
  /** Debounced search term, appended as ?q=. */
  search?: string;
  /** Current offset. */
  offset: number;
  /** Page size. */
  limit?: number;
  /** Extra query-key segment so sibling queries do not collide. */
  key?: string;
}

// The ONE paged list read across the platform: server-offset pagination
// with an optional ?q= search term, and the fallback poll only while SSE
// is degraded. Returns the OffsetPageResponse shape every list answers.
export function useEntityPage<T>({
  path,
  search,
  offset,
  limit = 50,
  key,
}: UseEntityPageOptions) {
  const query = search?.trim()
    ? `${path}?limit=${limit}&offset=${offset}&q=${encodeURIComponent(search.trim())}`
    : `${path}?limit=${limit}&offset=${offset}`;
  return useQuery({
    queryKey: ["platform", key ?? path, search ?? "", offset, limit],
    queryFn: ({ signal }) => apiGet<PageResp<T>>(query, { signal }),
    refetchInterval: useFallbackPollMs(30_000),
    placeholderData: (prev) => prev,
  });
}
