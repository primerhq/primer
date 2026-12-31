import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import type { SessionDescendants, SessionTreeRow } from "@/api/types";
import { Button, Sheet, useToastStore } from "@/components/ui";
import { countsText } from "../session-tree";
import { SessionTree } from "../SessionTree";
import { ofWorkspace } from "../workspace-links";

const ACTIONS = [
  { route: "interrupt", label: "Stop all", done: "Stopped" },
  { route: "pause", label: "Pause all", done: "Paused" },
  { route: "resume", label: "Resume all", done: "Resumed" },
] as const;

// The button and the panel for everything a session started, at any depth.
// Draws nothing until the answer says there is something below.
export function ChildSessionsPanel({
  wid,
  sid,
  canWrite,
}: {
  wid: string;
  sid: string;
  canWrite: boolean;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const below = useQuery({
    queryKey: queryKeys.sessionDescendants(sid),
    queryFn: ({ signal }) =>
      apiGet<SessionDescendants>(
        `/sessions/${encodeURIComponent(sid)}/descendants`,
        { signal },
      ),
    refetchInterval: useFallbackPollMs(15_000),
  });
  const data = below.data;
  if (!data?.total) return null;

  const workspaces = [
    ...new Map(data.items.map((row) => [row.workspace_id, row.workspace_name])),
  ].sort(([a], [b]) => Number(b === wid) - Number(a === wid));
  const openRow = (row: SessionTreeRow) => {
    setOpen(false);
    navigate(
      `/studio/w/${encodeURIComponent(row.workspace_id)}/s/${encodeURIComponent(row.session_id)}`,
    );
  };

  const run = async (action: (typeof ACTIONS)[number]) => {
    setBusy(action.route);
    try {
      await apiPost(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/${action.route}?with_children=true`,
        {},
      );
      pushToast({ tone: "success", message: action.done });
    } catch (err) {
      pushToast({
        tone: "error",
        message: readRefusal(err, "That did not work").sentence,
      });
    }
    setBusy(null);
    void queryClient.invalidateQueries({ queryKey: queryKeys.session(sid) });
    void queryClient.invalidateQueries({ queryKey: queryKeys.sessions(wid) });
  };

  return (
    <>
      <button
        type="button"
        aria-haspopup="dialog"
        onClick={() => setOpen(true)}
        className="rounded-md px-1 py-0.5 text-[13px] text-text-secondary underline-offset-2 hover:underline max-sm:min-h-[44px]"
        data-testid="children-button"
      >
        {countsText(data, "below")}
      </button>
      <button
        type="button"
        onClick={() =>
          navigate(
            `/studio/w/${encodeURIComponent(wid)}/m/${encodeURIComponent(sid)}`,
          )
        }
        className="rounded-md px-1 py-0.5 text-[13px] text-text-secondary underline-offset-2 hover:underline max-sm:min-h-[44px]"
      >
        Multiplexed Chat
      </button>
      <Sheet
        open={open}
        onOpenChange={setOpen}
        title="Sessions below"
        description="Stop all, Pause all and Resume all act on this session and everything below it. Stop ends the turns that run now; pause keeps them still until you resume."
        width={480}
        footer={
          <div className="flex flex-wrap gap-2">
            {ACTIONS.map((action) => (
              <Button
                key={action.route}
                busy={busy === action.route}
                disabled={!canWrite}
                onClick={() => void run(action)}
              >
                {action.label}
              </Button>
            ))}
          </div>
        }
      >
        {workspaces.map(([id, name]) => (
          <section key={id} aria-label={name} className="mb-3">
            {workspaces.length > 1 || id !== wid ? (
              <h3 className="mb-1 text-[12px] font-semibold text-text-muted">
                {name}
              </h3>
            ) : null}
            <SessionTree
              items={ofWorkspace(data.items, id)}
              label={`Sessions below in ${name}`}
              onOpen={openRow}
              onOpenStarter={(row) => {
                const starter = data.items.find(
                  (other) => other.session_id === row.parent_session_id,
                );
                if (starter) openRow(starter);
              }}
            />
          </section>
        ))}
        {data.hidden ? (
          <p className="mt-2 text-[12px] text-text-muted">
            {data.hidden === 1
              ? "1 more is in a workspace you cannot open."
              : `${data.hidden} more are in workspaces you cannot open.`}
          </p>
        ) : null}
      </Sheet>
    </>
  );
}
