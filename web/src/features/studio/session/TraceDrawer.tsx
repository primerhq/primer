// The trace drawer: a right slide-over showing one turn's execution timeline -
// per-turn LLM calls (model, prompt/completion tokens in tabular-nums,
// duration), tool-call timings, graph nodes and raw error details for
// debugging. Escape dismisses (Radix Sheet), a Close button sits in the title
// bar, and a Skeleton covers the loading state.
import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { Sheet, Skeleton } from "@/components/ui";
import { apiGet } from "@/api/client";

interface TimelineNode {
  kind: string;
  seq?: number;
  ts?: string;
  model?: string | null;
  profile_id?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  duration_ms?: number | null;
  status?: string | null;
  name?: string | null;
  code?: string | null;
  message?: string | null;
  node_id?: string | null;
  children?: TimelineNode[];
}

interface Timeline {
  turn_no: number;
  status?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  duration_ms?: number | null;
  children?: TimelineNode[];
}

function formatMs(ms: number | null | undefined): string {
  if (ms == null) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

function NodeRow({ node, depth }: { node: TimelineNode; depth: number }) {
  if (node.kind === "llm_call") {
    return (
      <div className="py-1" style={{ paddingLeft: `${depth * 12}px` }}>
        <span className="font-mono text-xs text-accent">model call</span>
        {node.model != null ? (
          <span className="ml-2 font-mono text-xs text-text-secondary">
            {node.model}
          </span>
        ) : null}
        <span className="ml-2 tabular font-mono text-xs text-text-muted">
          {node.input_tokens != null ? `${node.input_tokens} in` : ""}
          {node.output_tokens != null ? ` / ${node.output_tokens} out` : ""}
        </span>
        {node.duration_ms != null ? (
          <span className="ml-2 tabular font-mono text-xs text-text-muted">
            {formatMs(node.duration_ms)}
          </span>
        ) : null}
      </div>
    );
  }
  if (node.kind === "tool_call") {
    return (
      <div className="py-1" style={{ paddingLeft: `${depth * 12}px` }}>
        <span className="font-mono text-xs text-text">
          {node.name ?? "tool"}
        </span>
        {node.status != null ? (
          <span className="ml-2 text-xs text-text-muted">
            {node.status === "error" ? "failed" : "done"}
          </span>
        ) : null}
        {node.duration_ms != null ? (
          <span className="ml-2 tabular font-mono text-xs text-text-muted">
            {formatMs(node.duration_ms)}
          </span>
        ) : null}
      </div>
    );
  }
  if (node.kind === "error") {
    return (
      <div
        className="my-1 rounded bg-danger-dim px-2 py-1"
        style={{ marginLeft: `${depth * 12}px` }}
      >
        <p className="text-xs font-medium text-danger">
          {node.code ?? "error"}
        </p>
        {node.message != null ? (
          <p className="mt-0.5 font-mono text-xs text-text-secondary">
            {node.message}
          </p>
        ) : null}
      </div>
    );
  }
  if (node.kind === "graph_node") {
    return (
      <div className="py-1" style={{ paddingLeft: `${depth * 12}px` }}>
        <span className="font-mono text-xs text-info">
          node {node.node_id ?? ""}
        </span>
        {node.status != null ? (
          <span className="ml-2 text-xs text-text-muted">{node.status}</span>
        ) : null}
      </div>
    );
  }
  return null;
}

function renderNode(node: TimelineNode, depth: number): ReactNode {
  const rows: ReactNode[] = [
    <NodeRow
      key={`${node.kind}-${node.seq ?? depth}`}
      node={node}
      depth={depth}
    />,
  ];
  for (const child of node.children ?? []) {
    rows.push(
      <div key={`${child.kind}-${child.seq ?? 0}`}>
        {renderNode(child, depth + 1)}
      </div>,
    );
  }
  return <div key={`${node.kind}-wrap-${node.seq ?? depth}`}>{rows}</div>;
}

export interface TraceDrawerProps {
  open: boolean;
  onClose: () => void;
  sid: string;
  turnNo: number;
}

export function TraceDrawer({ open, onClose, sid, turnNo }: TraceDrawerProps) {
  const timelineQuery = useQuery({
    queryKey: ["trace", sid, turnNo],
    queryFn: ({ signal }) =>
      apiGet<Timeline>(
        `/sessions/${encodeURIComponent(sid)}/turns/${turnNo}/timeline`,
        { signal },
      ),
    enabled: open,
  });

  const timeline = timelineQuery.data ?? null;

  return (
    <Sheet
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title="Turn trace"
      width={420}
    >
      <div className="p-4" data-testid="trace-drawer">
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
          <div>
            <p className="mb-2 text-[13px] text-text-secondary">
              Turn {timeline.turn_no}
              {timeline.status != null ? (
                <span className="ml-2">({timeline.status})</span>
              ) : null}
              {timeline.duration_ms != null ? (
                <span className="ml-2 tabular font-mono text-xs">
                  {formatMs(timeline.duration_ms)}
                </span>
              ) : null}
            </p>
            <div className="space-y-1">
              {(timeline.children ?? []).map((node) => renderNode(node, 0))}
            </div>
          </div>
        )}
      </div>
    </Sheet>
  );
}
