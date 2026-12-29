import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { useAuth } from "@/features/auth/useAuth";
import type { AccessView } from "@/api/types";

// Who may write in a workspace: its owners, people with a "full" grant, and
// admins. The server works out the caller's level. Cached 60s; a read-only
// workspace disables every write action.
export function useCanWrite(workspaceId: string): boolean {
  const { isAdmin } = useAuth();

  const access = useQuery({
    queryKey: queryKeys.workspaceAccess(workspaceId),
    queryFn: ({ signal }) =>
      apiGet<AccessView>(
        `/workspaces/${encodeURIComponent(workspaceId)}/access`,
        { signal },
      ),
    staleTime: 60_000,
    enabled: workspaceId !== "" && !isAdmin,
  });

  const level = access.data?.your_level;
  return isAdmin || level === "owner" || level === "full";
}
