import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { useAuth } from "@/features/auth/useAuth";
import type { Access } from "@/api/types";

// Who may change a workspace's files: its owners, people with a "full"
// grant, and admins. Cached 60s; a read-only workspace disables every write
// action.
export function useCanWrite(workspaceId: string): boolean {
  const { isAdmin, auth } = useAuth();
  const userId = auth?.principal?.id ?? null;

  const access = useQuery({
    queryKey: queryKeys.workspaceAccess(workspaceId),
    queryFn: ({ signal }) =>
      apiGet<Access>(`/workspaces/${encodeURIComponent(workspaceId)}/access`, {
        signal,
      }),
    staleTime: 60_000,
    enabled: !isAdmin,
  });

  return (
    isAdmin ||
    Boolean(
      userId &&
        (access.data?.owners?.includes(userId) ||
          access.data?.grants?.[userId] === "full"),
    )
  );
}
