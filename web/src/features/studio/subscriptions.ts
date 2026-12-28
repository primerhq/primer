// What the console reads about a session's subscriptions, shared by the right
// panel's tab, its count and the line above the message box.
import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { UNANNOUNCED_POLL_MS } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import type { Subscription } from "@/api/types";
import { usePreferences } from "@/stores/preferences";
import { useTabsStore } from "./tabs/tabs-store";

// The session of the tab in front, when it is one of this workspace's.
export function useActiveSessionId(workspaceId: string): string | null {
  return useTabsStore((s) => {
    const group =
      s.groups.find((g) => g.id === s.focusedGroupId) ?? s.groups[0];
    const tab = group?.tabs.find((t) => t.id === group.activeTabId);
    return tab?.kind === "session" && tab.workspaceId === workspaceId
      ? tab.ref
      : null;
  });
}

// No event announces a change to a trigger's row, so the list is also read on a
// timer, live stream or not.
export function useSubscriptions(sid: string | null) {
  const query = useQuery({
    queryKey: queryKeys.sessionWaits(sid ?? ""),
    queryFn: ({ signal }) =>
      apiGet<{ items: Subscription[] }>(
        `/sessions/${encodeURIComponent(sid ?? "")}/waits`,
        { signal },
      ),
    enabled: sid != null && sid !== "",
    refetchInterval: UNANNOUNCED_POLL_MS,
    refetchOnMount: "always",
  });
  const data = query.data?.items;
  return {
    items: Array.isArray(data) ? data : [],
    isPending: query.isPending,
    // A failed re-read keeps the last good list on screen.
    failed: query.isError && query.data == null,
  };
}

// Opens the right panel (a sheet on a phone) on the Subscriptions tab.
export function showSubscriptions(): void {
  const prefs = usePreferences.getState();
  if (prefs.focusMode) prefs.toggleFocusMode();
  usePreferences.getState().setRightPanelTab("subscriptions");
  usePreferences.getState().setRightPanelOpen(true);
}
