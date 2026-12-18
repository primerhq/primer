// The trace drawer: a right slide-over that browses the execution timeline
// across EVERY turn of a session. A turn navigator (prev / select / next)
// addresses one turn; a summary strip shows its status, duration, model and
// tool call counts, token totals and errors; a waits notice surfaces park
// segments; and the execution tree renders model calls, tool round-trips,
// graph nodes and raw error details with tree-guide indentation. While the
// session runs, both the turn list and a running turn's timeline refresh
// every 4 seconds. Escape dismisses (Radix Sheet), a Close button sits in
// the title bar, and a Skeleton covers the loading state.
import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  AlertTriangle,
  ChevronLeft,
  ChevronRight,
  Cpu,
  Workflow,
  Wrench,
} from "lucide-react";
import { Badge, Button, Select, Sheet, Skeleton } from "@/components/ui";
import { apiGet } from "@/api/client";
import type { BadgeTone } from "@/components/ui";

interface TurnSummary {
  turn_no: number;
  terminal_seq?: number | null;
  status?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  duration_ms?: number | null;
  llm_calls: number;
  tool_calls: number;
  error_count: number;
  input_tokens: number;
  output_tokens: number;
  wait_ms: number;
}

interface TurnsResponse {
  session_id: string;
  total_turns: number;
  turns: TurnSummary[];
}

interface TimelineNode {
  kind: string;
  seq?: number;
  ts?: string;
  model?: string | null;
  profile_id?: string | null;
  provider_id?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  duration_ms?: number | null;
  status?: string | null;
  name?: string | null;
  code?: string | null;
  message?: string | null;
  node_id?: string | null;
  node_kind?: string | null;
  children?: TimelineNode[];
}

interface WaitSegment {
  from?: string | null;
  to?: string | null;
  ms?: number | null;
  event_key?: string | null;
}

interface Timeline {
  turn_no: number;
  status?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  duration_ms?: number | null;
  waits?: WaitSegment[];
  children?: TimelineNode[];
}

function formatMs(ms: number | null | undefined): string {
  if (ms == null) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

function statusTone(status?: string | null): BadgeTone {
  if (status === "completed") return "success";
  if (status === "failed") return "danger";
  if (status === "running") return "info";
  return "neutral";
}

// ---- the execution tree ------------------------------------------------------

// One node row: icon by kind, identity, status, duration. Children render
// beneath it inside a tree-guide column (the border-l container).
function NodeBlock({ node }: { node: TimelineNode }): ReactNode {
  let row: ReactNode = null;
  if (node.kind === "llm_call") {
    row = (
      <div className="flex flex-wrap items-center gap-1.5 py-1">
        <Cpu aria-hidden="true" size={13} className="shrink-0 text-accent" />
        <span className="text-[13px] font-medium text-text">Model call</span>
        {node.model != null ? (
          <span className="rounded bg-bg-2 px-1.5 py-0.5 font-mono text-[12px] text-text-secondary">
            {node.model}
          </span>
        ) : null}
        {node.profile_id != null ? (
          <span className="font-mono text-[12px] text-text-muted">
            {node.profile_id}
          </span>
        ) : null}
        <span className="tabular-nums font-mono text-[12px] text-text-muted">
          {node.input_tokens != null ? `${node.input_tokens} in` : ""}
          {node.output_tokens != null ? ` / ${node.output_tokens} out` : ""}
        </span>
        {node.duration_ms != null ? (
          <span className="tabular-nums font-mono text-[12px] text-text-muted">
            {formatMs(node.duration_ms)}
          </span>
        ) : null}
      </div>
    );
  } else if (node.kind === "tool_call") {
    row = (
      <div className="flex flex-wrap items-center gap-1.5 py-1">
        <Wrench
          aria-hidden="true"
          size={13}
          className="shrink-0 text-text-secondary"
        />
        <span className="text-[13px] font-medium text-text">
          {node.name ?? "tool"}
        </span>
        {node.status != null ? (
          <Badge tone={node.status === "error" ? "danger" : "success"}>
            {node.status === "error" ? "failed" : "done"}
          </Badge>
        ) : null}
        {node.duration_ms != null ? (
          <span className="tabular-nums font-mono text-[12px] text-text-muted">
            {formatMs(node.duration_ms)}
          </span>
        ) : null}
      </div>
    );
  } else if (node.kind === "node" || node.kind === "graph_node") {
    row = (
      <div className="flex flex-wrap items-center gap-1.5 py-1">
        <Workflow aria-hidden="true" size={13} className="shrink-0 text-info" />
        <span className="text-[13px] font-medium text-text">
          {node.node_kind ?? "graph"} node
        </span>
        {node.node_id != null ? (
          <span className="font-mono text-[12px] text-text-muted">
            {node.node_id}
          </span>
        ) : null}
        {node.status != null ? (
          <span className="text-[12px] text-text-muted">{node.status}</span>
        ) : null}
        {node.duration_ms != null ? (
          <span className="tabular-nums font-mono text-[12px] text-text-muted">
            {formatMs(node.duration_ms)}
          </span>
        ) : null}
      </div>
    );
  } else if (node.kind === "error") {
    row = (
      <div className="my-1 rounded-md bg-danger-dim px-2 py-1.5">
        <div className="flex items-center gap-1.5">
          <AlertTriangle
            aria-hidden="true"
            size={13}
            className="shrink-0 text-danger"
          />
          <p className="text-[13px] font-medium text-danger">
            {node.code ?? "error"}
          </p>
        </div>
        {node.message != null ? (
          <p className="mt-0.5 font-mono text-[12px] text-text-secondary">
            {node.message}
          </p>
        ) : null}
      </div>
    );
  } else {
    return null;
  }
  const children = node.children ?? [];
  return (
    <div>
      {row}
      {children.length > 0 ? (
        <div className="ml-1.5 border-l border-border-subtle pl-3">
          {children.map((child, i) => (
            <NodeBlock key={`${child.kind}-${child.seq ?? i}`} node={child} />
          ))}
        </div>
      ) : null}
    </div>
  );
}

// ---- the drawer -------------------------------------------------------------

export interface TraceDrawerProps {
  open: boolean;
  onClose: () => void;
  sid: string;
  /** The turn to show when the drawer opens, or null to let the drawer pick
      the latest active turn on its own. */
  initialTurnNo: number | null;
  /** While the session runs, the turn list and a running turn's timeline
      poll every 4 seconds. */
  sessionRunning: boolean;
}

export function TraceDrawer({
  open,
  onClose,
  sid,
  initialTurnNo,
  sessionRunning,
}: TraceDrawerProps) {
  // The turn the user picked INSIDE the drawer; it outranks initialTurnNo
  // and resets whenever the drawer opens (the header toggle always lets the
  // drawer choose the latest turn again).
  const [selectedTurnNo, setSelectedTurnNo] = useState<number | null>(null);
  useEffect(() => {
    if (open) setSelectedTurnNo(null);
  }, [open]);

  const turnsQuery = useQuery({
    queryKey: ["trace-turns", sid],
    queryFn: ({ signal }) =>
      apiGet<TurnsResponse>(`/sessions/${encodeURIComponent(sid)}/turns`, {
        signal,
      }),
    enabled: open,
    refetchInterval: sessionRunning ? 4_000 : false,
  });

  const turns = turnsQuery.data?.turns ?? [];

  // The turn to show: an explicit pick (inside the drawer or from the
  // assistant row) wins; otherwise the newest turn with calls, falling back
  // to the last turn.
  const autoTurnNo = useMemo(() => {
    if (turns.length === 0) return null;
    const populated = turns.filter(
      (t) => t.llm_calls + t.tool_calls + t.error_count > 0,
    );
    const pool = populated.length > 0 ? populated : turns;
    return pool[pool.length - 1]?.turn_no ?? null;
  }, [turns]);
  const activeTurnNo = selectedTurnNo ?? initialTurnNo ?? autoTurnNo;

  const timelineQuery = useQuery({
    queryKey: ["trace", sid, activeTurnNo],
    queryFn: ({ signal }) =>
      apiGet<Timeline>(
        `/sessions/${encodeURIComponent(sid)}/turns/${activeTurnNo}/timeline`,
        { signal },
      ),
    enabled: open && activeTurnNo != null,
    refetchInterval: (query) =>
      query.state.data?.status === "running" ? 4_000 : false,
  });

  const timeline = timelineQuery.data ?? null;
  const summary =
    activeTurnNo != null
      ? (turns.find((t) => t.turn_no === activeTurnNo) ?? null)
      : null;

  const move = (delta: number) => {
    if (activeTurnNo == null) return;
    const next = activeTurnNo + delta;
    const target = next >= 0 && next < turns.length ? turns[next] : undefined;
    if (target != null) setSelectedTurnNo(target.turn_no);
  };

  const firstTurnNo = turns[0]?.turn_no ?? null;
  const lastTurnNo = turns[turns.length - 1]?.turn_no ?? null;

  // A turn other than the active one that has calls: the empty state offers
  // a jump to the LATEST such turn.
  const jumpTarget = useMemo(() => {
    const others = turns.filter(
      (t) =>
        t.turn_no !== activeTurnNo &&
        t.llm_calls + t.tool_calls + t.error_count > 0,
    );
    return others.length > 0 ? others[others.length - 1] : null;
  }, [turns, activeTurnNo]);

  const waits = timeline?.waits ?? [];
  const totalWaitMs = waits.reduce((sum, w) => sum + (w.ms ?? 0), 0);
  const waitEventKey =
    waits.find((w) => w.event_key != null)?.event_key ?? null;

  return (
    <Sheet
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title="Turn trace"
      description="Execution timeline of model calls, tools, and waits across every turn."
      width={580}
    >
      <div className="flex flex-col gap-4" data-testid="trace-drawer">
        {turnsQuery.isPending ? (
          <div className="space-y-2">
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-4 w-3/4" />
            <Skeleton className="h-4 w-1/2" />
          </div>
        ) : turnsQuery.error != null ? (
          <p className="text-[13px] text-danger">
            Could not load the turn list.
          </p>
        ) : (
          <>
            {turns.length > 0 ? (
              <div className="flex items-center gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  aria-label="Previous turn"
                  disabled={
                    activeTurnNo == null ||
                    firstTurnNo == null ||
                    activeTurnNo <= firstTurnNo
                  }
                  onClick={() => move(-1)}
                >
                  <ChevronLeft aria-hidden="true" size={14} />
                </Button>
                <Select
                  aria-label="Select turn"
                  className="flex-1"
                  options={turns
                    .slice()
                    .reverse()
                    .map((t) => ({
                      value: String(t.turn_no),
                      label: `Turn ${t.turn_no + 1} · ${t.status ?? "unknown"} · ${
                        t.llm_calls + t.tool_calls
                      } calls${
                        t.duration_ms != null
                          ? ` · ${formatMs(t.duration_ms)}`
                          : ""
                      }`,
                    }))}
                  value={
                    activeTurnNo != null ? String(activeTurnNo) : undefined
                  }
                  onValueChange={(v) => setSelectedTurnNo(Number(v))}
                />
                <Button
                  variant="secondary"
                  size="sm"
                  aria-label="Next turn"
                  disabled={
                    activeTurnNo == null ||
                    lastTurnNo == null ||
                    activeTurnNo >= lastTurnNo
                  }
                  onClick={() => move(1)}
                >
                  <ChevronRight aria-hidden="true" size={14} />
                </Button>
              </div>
            ) : null}

            {timelineQuery.isPending ? (
              <div className="space-y-2">
                <Skeleton className="h-4 w-full" />
                <Skeleton className="h-4 w-3/4" />
                <Skeleton className="h-4 w-1/2" />
              </div>
            ) : timeline == null ? (
              <p className="text-[13px] text-text-secondary">
                No trace for this turn yet.
              </p>
            ) : (
              <>
                {summary != null ? (
                  <div className="grid grid-cols-2 gap-x-4 gap-y-2 rounded-lg border border-border-subtle bg-bg-1 p-3">
                    <div className="flex items-center gap-2">
                      <Badge tone={statusTone(summary.status)}>
                        {summary.status ?? "unknown"}
                      </Badge>
                      {summary.duration_ms != null ? (
                        <span className="tabular-nums text-[13px] text-text-muted">
                          {formatMs(summary.duration_ms)}
                        </span>
                      ) : null}
                    </div>
                    <div className="text-[13px] text-text-muted">
                      <span className="tabular-nums font-medium text-text">
                        {summary.llm_calls}
                      </span>{" "}
                      model calls
                    </div>
                    <div className="tabular-nums text-[13px] text-text-muted">
                      <span className="text-text">
                        <span className="tabular-nums">
                          {summary.input_tokens}
                        </span>{" "}
                        in
                      </span>{" "}
                      /{" "}
                      <span className="text-text">
                        <span className="tabular-nums">
                          {summary.output_tokens}
                        </span>{" "}
                        out
                      </span>
                    </div>
                    <div className="flex items-center gap-2 text-[13px] text-text-muted">
                      <span className="tabular-nums font-medium text-text">
                        {summary.tool_calls}
                      </span>{" "}
                      tool calls
                      {summary.error_count > 0 ? (
                        <Badge tone="danger">
                          <span className="tabular-nums">
                            {summary.error_count}
                          </span>{" "}
                          errors
                        </Badge>
                      ) : null}
                    </div>
                  </div>
                ) : null}

                {waits.length > 0 ? (
                  <div
                    className="rounded-lg border border-warn-dim bg-warn-dim px-3 py-2 text-[13px] text-warn"
                    data-testid="trace-waits"
                  >
                    <span className="tabular-nums">
                      {waits.length === 1 ? "1 wait" : `${waits.length} waits`}
                    </span>{" "}
                    totaling{" "}
                    <span className="tabular-nums">
                      {formatMs(totalWaitMs)}
                    </span>
                    {waitEventKey != null ? (
                      <span className="ml-1 font-mono text-[12px]">
                        ({waitEventKey})
                      </span>
                    ) : null}
                  </div>
                ) : null}

                {(timeline.children ?? []).length === 0 ? (
                  <div className="flex flex-col items-start gap-2">
                    <p className="text-[13px] text-text-secondary">
                      No model or tool calls were recorded for this turn.
                    </p>
                    {jumpTarget != null ? (
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => setSelectedTurnNo(jumpTarget.turn_no)}
                      >
                        Jump to latest active turn
                      </Button>
                    ) : null}
                  </div>
                ) : (
                  <div className="flex flex-col">
                    {(timeline.children ?? []).map((node, i) => (
                      <NodeBlock
                        key={`${node.kind}-${node.seq ?? i}`}
                        node={node}
                      />
                    ))}
                  </div>
                )}
              </>
            )}
          </>
        )}
      </div>
    </Sheet>
  );
}
