// The caller's own sign-in to an MCP toolset: its state, and the two ways to
// change it. The browser that starts a sign-in is the only one that can finish
// it, so Connect is always a press in the console.
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, readRefusal } from "@/api/client";

export interface SignInStatus {
  state?: string;
  reason?: string | null;
}

export function useToolsetSignIn(toolsetId: string) {
  const queryClient = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The provider's page of the sign-in under way: a browser may hold back the
  // tab, so a link to it stands beside the button.
  const [page, setPage] = useState<string | null>(null);
  const base = `/toolsets/${encodeURIComponent(toolsetId)}/oauth`;
  const queryKey = ["platform", "/toolsets", toolsetId, "oauth"];

  const status = useQuery({
    queryKey,
    queryFn: ({ signal }) => apiGet<SignInStatus>(`${base}/status`, { signal }),
    // The provider's page is another tab: coming back shows what came of it.
    refetchOnWindowFocus: "always",
  });

  const run = async (act: () => Promise<void>): Promise<void> => {
    setError(null);
    setPage(null);
    setBusy(true);
    try {
      await act();
      await queryClient.invalidateQueries({ queryKey });
    } catch (err) {
      setError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  const connect = () =>
    run(async () => {
      const answer = await apiPost<{ authorize_url?: string | null }>(
        `${base}/start`,
      );
      if (answer.authorize_url) {
        setPage(answer.authorize_url);
        window.open(answer.authorize_url, "_blank", "noopener");
      }
    });
  const disconnect = () =>
    run(async () => {
      await apiPost(`${base}/disconnect`);
    });

  const waiting = status.data?.state === "connected" ? null : page;
  return { status, error, busy, page: waiting, connect, disconnect };
}
