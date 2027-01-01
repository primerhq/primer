import { useQuery } from "@tanstack/react-query";
import { useCallback } from "react";
import { useSearchParams } from "react-router-dom";
import { apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";

// The browser the agent drives, as the server sees it. TanStack keeps the
// last data when a background read fails, so a lost read does not blank the
// button; the server's next answer wins.
export interface BrowserInfo {
  running: boolean;
  may_control: boolean;
}

export function useBrowser(sid: string, enabled: boolean): BrowserInfo | null {
  const info = useQuery({
    queryKey: queryKeys.browser(sid),
    queryFn: ({ signal }) =>
      apiGet<BrowserInfo>(`/sessions/${encodeURIComponent(sid)}/browser`, {
        signal,
      }),
    enabled: enabled && sid !== "",
    refetchInterval: 10_000,
    staleTime: 5_000,
    refetchOnWindowFocus: true,
  });
  return info.data ?? null;
}

export const BROWSER_PARAM = "browser";

// Which session's browser pop-up the address asks for. The other parameters
// are kept, so opening or closing it never drops the caller's own state.
export function useBrowserParam(): {
  sid: string | null;
  open: (sid: string) => void;
  close: () => void;
} {
  const [params, setParams] = useSearchParams();
  const sid = params.get(BROWSER_PARAM);
  const open = useCallback(
    (next: string) => {
      const copy = new URLSearchParams(params);
      copy.set(BROWSER_PARAM, next);
      setParams(copy);
    },
    [params, setParams],
  );
  const close = useCallback(() => {
    const copy = new URLSearchParams(params);
    copy.delete(BROWSER_PARAM);
    setParams(copy, { replace: true });
  }, [params, setParams]);
  return { sid, open, close };
}
