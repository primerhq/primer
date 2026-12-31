import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { apiDelete, apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { SessionDescendants, WorkspaceSession } from "@/api/types";
import { useToastStore } from "@/components/ui";
import { ConfirmDialog } from "@/features/platform/shared/ConfirmDialog";
import { useTabsStore } from "../tabs/tabs-store";

const SESSION_TABS = new Set([
  "session",
  "multiplex",
  "canvas",
  "graph",
  "audit",
]);

// Mounted only while open. What is below is read on every opening, and the
// button waits for it, because the delete cannot be undone.
export function DeleteSessionDialog({
  wid,
  sid,
  name,
  onClose,
}: {
  wid: string;
  sid: string;
  name: string;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);
  const [keep, setKeep] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<unknown>(null);

  // Read again on every opening: whether to force depends on it.
  const session = useSession(sid, "always");
  const parentId = session.data?.parent_session_id ?? "";
  const parent = useSession(parentId);
  const below = useQuery({
    queryKey: queryKeys.sessionDescendants(sid),
    queryFn: ({ signal }) =>
      apiGet<SessionDescendants>(
        `/sessions/${encodeURIComponent(sid)}/descendants`,
        { signal },
      ),
    refetchOnMount: "always",
  });

  const ready =
    session.data != null &&
    session.isFetchedAfterMount &&
    below.isFetchedAfterMount;
  const total = below.data?.total ?? 0;
  const items = below.data?.items ?? [];
  const running = below.data?.running ?? 0;
  const locked =
    (below.data?.hidden ?? 0) + items.filter((r) => !r.deletable).length;
  const cascade = total > 0 && !keep && locked === 0;
  // The server asks for force while a status is running, which a session that
  // waits for an answer keeps; what is said on screen follows the turns.
  const force =
    session.data?.status === "running" ||
    (cascade && items.some((r) => r.status === "running"));

  const remove = async () => {
    if (!ready || deleting || below.error) return;
    setDeleting(true);
    setError(null);
    const params = new URLSearchParams();
    if (total > 0) params.set("children", cascade ? "cascade" : "keep");
    if (force) params.set("force", "true");
    const query = params.toString();
    try {
      await apiDelete(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}${query ? `?${query}` : ""}`,
      );
    } catch (err) {
      setError(err);
      setDeleting(false);
      // A child or a turn may have started since: read both again.
      void below.refetch();
      void session.refetch();
      return;
    }
    const gone = new Set([
      sid,
      ...(cascade ? items.map((r) => r.session_id) : []),
    ]);
    // Leave first, or the route would open the tab again.
    const open = /\/(?:s|m|canvas|graph|audit)\/([^/]+)$/.exec(pathname)?.[1];
    if (open && gone.has(decodeURIComponent(open))) {
      const at = pathname.split("/")[3];
      navigate(`/studio/w/${at}`);
    }
    const tabs = useTabsStore.getState();
    for (const group of tabs.groups) {
      for (const tab of group.tabs) {
        if (SESSION_TABS.has(tab.kind) && gone.has(tab.ref)) {
          tabs.closeTab(group.id, tab.id);
        }
      }
    }
    // Only after the tabs are closed, or an open view would read what is gone.
    for (const id of gone) {
      queryClient.removeQueries({ queryKey: queryKeys.session(id) });
    }
    // Others still name them: a parent's children, a kept child's parent.
    void queryClient.invalidateQueries({ queryKey: ["session"] });
    void queryClient.invalidateQueries({ queryKey: ["workspaces"] });
    void queryClient.invalidateQueries({ queryKey: queryKeys.allSessions });
    void queryClient.invalidateQueries({ queryKey: queryKeys.pendingYields });
    pushToast({
      tone: "success",
      message:
        gone.size === 1 ? "Session deleted" : `${gone.size} sessions deleted`,
    });
    onClose();
  };

  const sentence = [
    "Its messages and its canvas are removed. This cannot be undone.",
    session.data?.session_state === "running"
      ? "It is working now and is stopped first."
      : "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <ConfirmDialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={`Delete "${name}"?`}
      description={sentence}
      confirmLabel={cascade ? `Delete ${total + 1} sessions` : "Delete session"}
      busy={deleting || (!ready && !below.error && !session.error)}
      error={error ?? below.error ?? session.error}
      onConfirm={() => void remove()}
    >
      {total > 0 ? (
        <fieldset className="mt-3 flex flex-col gap-2 text-[13px] text-text">
          <legend className="mb-2 text-text-secondary">
            {total === 1
              ? "There is 1 session below it."
              : `There are ${total} sessions below it.`}
            {running === 1 ? " 1 is working now." : ""}
            {running > 1 ? ` ${running} are working now.` : ""}
          </legend>
          <label className="flex items-start gap-2 max-sm:min-h-[44px]">
            <input
              type="radio"
              name="children"
              checked={cascade}
              disabled={locked > 0}
              onChange={() => setKeep(false)}
              className="mt-0.5"
            />
            <span>
              Delete them too.
              {locked > 0
                ? ` Not possible: ${locked} of them ${locked === 1 ? "is" : "are"} in a workspace you cannot change.`
                : ""}
              {locked === 0 && running === 1
                ? " The one that is working is stopped first."
                : ""}
              {locked === 0 && running > 1
                ? ` The ${running} that are working are stopped first.`
                : ""}
            </span>
          </label>
          <label className="flex items-start gap-2 max-sm:min-h-[44px]">
            <input
              type="radio"
              name="children"
              checked={!cascade}
              onChange={() => setKeep(true)}
              className="mt-0.5"
            />
            <span>
              Keep them.{" "}
              {parentId
                ? parent.data?.name
                  ? `They move up to "${parent.data.name}".`
                  : "They move up one level."
                : "They become sessions of their own."}
            </span>
          </label>
        </fieldset>
      ) : null}
    </ConfirmDialog>
  );
}

function useSession(sid: string, refetchOnMount: true | "always" = true) {
  return useQuery({
    queryKey: queryKeys.session(sid),
    queryFn: ({ signal }) =>
      apiGet<WorkspaceSession>(`/sessions/${encodeURIComponent(sid)}`, {
        signal,
      }),
    enabled: sid !== "",
    refetchOnMount,
  });
}
