import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import type { components } from "@/api/schema";

// One entry of GET /workspace_providers/_choices, which every user may read.
export type ProviderChoice = components["schemas"]["WorkspaceProviderChoice"];

export function useProviderChoices(enabled: boolean) {
  return useQuery({
    queryKey: ["platform", "/workspace_providers", "_choices"],
    queryFn: ({ signal }) =>
      apiGet<{ items: ProviderChoice[] }>("/workspace_providers/_choices", {
        signal,
      }),
    enabled,
  });
}
