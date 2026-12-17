import { useQueryClient } from "@tanstack/react-query";
import { apiDelete } from "@/api/client";

// Bulk-delete helper: removes each id, then invalidates the list query so
// the rows disappear without a manual refetch. Returned as the handler
// EntityListPage expects for `onDeleteSelected`.
export function useBulkDelete(basePath: string) {
  const queryClient = useQueryClient();
  return async (ids: string[]) => {
    await Promise.all(
      ids.map((id) => apiDelete(`${basePath}/${encodeURIComponent(id)}`)),
    );
    await queryClient.invalidateQueries({ queryKey: ["platform", basePath] });
  };
}
