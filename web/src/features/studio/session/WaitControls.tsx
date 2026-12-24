// Non-blocking waits + the "Stop waiting" bar. Renders the session's waiting
// waits (GET /sessions/{sid}/waits?state=waiting, polled via the SSE-aware
// fallback interval) and, when the session is parked on a timed/event yield,
// a bar with an isolated countdown and a Stop button that posts the
// tool-agnostic cancel with expected_tool_name (a 409 approval_stale is a calm
// "Already resumed" toast, not an error). Polling stops cleanly once the
// session has ended.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, ApiError } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import { useToastStore } from "@/components/ui";
import { CountdownTimer } from "./ElapsedTimer";
import type { SessionRow } from "./SessionHeader";

interface WaitRow {
  id?: string;
  tool_name: string;
  tool_call_id: string;
  on: string;
  deadline: string;
  state: string;
}

// The gate tools never earn the wait bar (they have their own cards).
const GATES = ["_approval", "ask_user"];

interface WaitPark {
  tool: string;
  tcid: string;
  meta: Record<string, unknown>;
}

// Resolve what a parked session is waiting on (port of the legacy
// NV_waitParkOf): a non-gate yield earns the bar; a graph park's outer yield
// is labelled _approval whatever the leaf is, so the leaf is read off the
// checkpoint's pending agent yields.
// Exported: SessionView's jobs-running bar hides itself whenever this finds a
// machine wait, so the wait bar and the bar never stack.
export function waitParkOf(session: SessionRow): WaitPark | null {
  if (session.status === "ended" || session.parked_status == null) return null;
  const ps = session.parked_state as
    | {
        yielded?: {
          tool_name?: string;
          resume_metadata?: Record<string, unknown>;
        };
        tool_call_id?: string;
        graph_checkpoint?: {
          pending_agent_yields?: Array<Record<string, unknown>>;
        };
      }
    | null
    | undefined;
  if (ps == null) return null;
  const yielded = ps.yielded ?? {};
  const meta = yielded.resume_metadata ?? {};
  const tcid =
    ps.tool_call_id ??
    (typeof meta.tool_call_id === "string" ? meta.tool_call_id : undefined);
  if (tcid == null) return null;
  const tool = yielded.tool_name;
  if (tool != null && !GATES.includes(tool)) return { tool, tcid, meta };
  const entries = ps.graph_checkpoint?.pending_agent_yields ?? [];
  for (const entry of entries) {
    if (
      entry.tool_call_id === tcid &&
      typeof entry.tool_name === "string" &&
      !GATES.includes(entry.tool_name)
    ) {
      return {
        tool: entry.tool_name,
        tcid,
        meta: (entry.resume_metadata as Record<string, unknown>) ?? {},
      };
    }
  }
  return null;
}

function waitLabel(park: WaitPark): string {
  if (park.tool === "canvas_wait") return "Waiting for a canvas interaction";
  if (park.tool === "sleep") return "Sleeping";
  if (park.tool === "watch_files") return "Watching files";
  if (park.tool === "wait_for_event") {
    const types = Array.isArray(park.meta.event_types)
      ? park.meta.event_types
      : [];
    if (types.length > 0) return `Waiting for ${types.join(", ")}`;
  }
  return `Waiting on ${park.tool}`;
}

export interface WaitControlsProps {
  sid: string;
  session: SessionRow;
  canDecide: boolean;
}

export function WaitControls({ sid, session, canDecide }: WaitControlsProps) {
  const pushToast = useToastStore((s) => s.push);
  const queryClient = useQueryClient();
  const ended = session.status === "ended";
  const pollMs = useFallbackPollMs(15_000);

  // The waiting waits: polled only while the stream is degraded, and stopped
  // entirely once the session has ended (its waits are dropped on end).
  const waitsQuery = useQuery({
    queryKey: queryKeys.sessionWaits(sid),
    queryFn: ({ signal }) =>
      apiGet<{ items: WaitRow[] }>(
        `/sessions/${encodeURIComponent(sid)}/waits?state=waiting`,
        { signal },
      ),
    refetchInterval: ended ? false : pollMs,
    enabled: !ended,
  });

  const park = waitParkOf(session);

  const cancelWait = (waitId: string): void => {
    void apiPost(
      `/sessions/${encodeURIComponent(sid)}/waits/${encodeURIComponent(waitId)}/cancel`,
      {
        reason: null,
      },
    ).catch(() => {
      pushToast({ tone: "info", message: "Could not stop waiting" });
    });
  };

  const cancelYield = (): void => {
    if (park == null) return;
    void apiPost(
      `/sessions/${encodeURIComponent(sid)}/yields/${encodeURIComponent(park.tcid)}/cancel`,
      { reason: "stopped by the operator", expected_tool_name: park.tool },
    )
      .then(() => {
        void queryClient.invalidateQueries({
          queryKey: queryKeys.session(sid),
        });
      })
      .catch((err: unknown) => {
        if (
          err instanceof ApiError &&
          err.status === 409 &&
          err.code === "approval_stale"
        ) {
          pushToast({ tone: "info", message: "Already resumed" });
          return;
        }
        pushToast({ tone: "error", message: "Could not stop waiting" });
      });
  };

  const waits = Array.isArray(waitsQuery.data?.items)
    ? (waitsQuery.data as { items: WaitRow[] }).items
    : [];
  if (waits.length === 0 && park == null) return null;

  return (
    <div
      className="shrink-0 border-t border-border-subtle px-4 py-2"
      data-testid="wait-controls"
    >
      {park != null ? (
        <div className="flex items-center gap-3 py-1" data-testid="wait-bar">
          <span className="text-[13px] text-text-secondary">
            {waitLabel(park)}
          </span>
          {session.parked_until != null ? (
            <CountdownTimer deadline={session.parked_until} active={!ended} />
          ) : null}
          <span className="flex-1" />
          {canDecide ? (
            <button
              type="button"
              onClick={cancelYield}
              className="min-h-[44px] rounded-md border border-border-control bg-bg-2 px-3 py-1 text-[13px] text-text hover:bg-bg-hover sm:min-h-0"
              data-testid="stop-waiting"
            >
              Stop waiting
            </button>
          ) : (
            <span className="text-[12px] text-text-muted">
              You need full access to this workspace to decide this.
            </span>
          )}
        </div>
      ) : null}
      {waits.map((w) => (
        <div
          key={w.id}
          className="flex items-center gap-3 py-1"
          data-testid={`wait-row:${w.id}`}
        >
          <span className="text-[13px] text-text-secondary">{w.on}</span>
          <span className="text-[12px] text-text-muted" title={w.deadline}>
            {w.deadline.slice(11, 19)}
          </span>
          <span className="flex-1" />
          <button
            type="button"
            onClick={() => {
              if (w.id != null) cancelWait(w.id);
            }}
            className="min-h-[44px] rounded-md border border-border-control bg-bg-2 px-3 py-1 text-[13px] text-text hover:bg-bg-hover sm:min-h-0"
          >
            Stop waiting
          </button>
        </div>
      ))}
    </div>
  );
}
