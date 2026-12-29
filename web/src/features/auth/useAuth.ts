import { hashKey, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { AuthStatus } from "@/api/types";

// The one read of the auth gate. TanStack Query owns the cache; the gate
// components below read from here and nowhere else.
export function useAuth() {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: queryKeys.authStatus,
    queryFn: ({ signal }) => apiGet<AuthStatus>("/auth/status", { signal }),
  });

  const auth = query.data ?? null;
  // Auth-disabled installs answer sign_in_method "auth_disabled" and run
  // every request as the system admin; that, or role "admin", is admin.
  const isAdmin =
    auth != null &&
    (auth.sign_in_method === "auth_disabled" || auth.role === "admin");

  const afterSignOut = async (): Promise<void> => {
    // The gate watches the status query, so that one stays and is asked again:
    // a query that is removed tells nobody, and the console would stay open.
    queryClient.removeQueries({
      predicate: ({ queryHash }) => queryHash !== hashKey(queryKeys.authStatus),
    });
    await queryClient.invalidateQueries({ queryKey: queryKeys.authStatus });
  };

  const logout = async (): Promise<void> => {
    await apiPost("/auth/logout");
    await afterSignOut();
  };

  const logoutAll = async (): Promise<void> => {
    await apiPost("/auth/logout-all");
    await afterSignOut();
  };

  return {
    auth,
    isLoading: query.isLoading,
    error: query.error,
    refetch: query.refetch,
    isAdmin,
    role: auth?.role ?? null,
    username: auth?.username ?? null,
    logout,
    logoutAll,
  };
}
