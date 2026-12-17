// The graph run view: a clean, lightweight SVG DAG (zero graph-library
// bloat) over the graph definition + the run's per-node states. Layers come
// from a longest-path assignment over the static edges; conditional edges
// point at a small router diamond beside their source. Statuses ride the
// app's semantic tokens: pending neutral, running accent (pulsing), waiting
// attention amber, ended success, failed danger. Clicking a node opens its
// inspector (status, kind, iteration, timing, error).
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { X } from "lucide-react";
import { apiGet, readRefusal } from "@/api/client";
import { Banner, Button, EmptyState, Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import type { Graph, WorkspaceSession } from "@/api/types";

interface NodeState {
  node_id: string;
  kind: string;
  status: "pending" | "running" | "waiting" | "ended" | "failed";
  iteration?: number | null;
  last_run_at?: string | null;
  error?: string | null;
}

interface NodeStatesResponse {
  items: NodeState[];
  run_id: string;
  graph_id: string;
}

interface GraphNode {
  id: string;
  kind: string;
  description?: string | null;
}

interface GraphEdge {
  kind: "static" | "conditional";
  from_node?: string;
  to_node?: string;
  router?: string;
}

const NODE_W = 168;
const NODE_H = 44;
const GAP_X = 48;
const GAP_Y = 72;
const TERMINAL_STATUSES = new Set(["ended", "failed", "cancelled"]);

export interface GraphRunViewerProps {
  wid: string;
  sid: string;
}

export function GraphRunViewer({ wid, sid }: GraphRunViewerProps) {
  const [zoom, setZoom] = useState(1);
  const [selected, setSelected] = useState<string | null>(null);

  // The session row carries the graph binding: graph_id + lifecycle status
  // (polling stands down once the session is terminal).
  const sessionQuery = useQuery({
    queryKey: ["session", sid],
    queryFn: ({ signal }) =>
      apiGet<WorkspaceSession>(`/sessions/${encodeURIComponent(sid)}`, {
        signal,
      }),
    enabled: sid !== "",
  });

  const binding = sessionQuery.data?.binding ?? null;
  const graphId =
    binding != null && binding.kind === "graph" ? binding.graph_id : null;
  const sessionStatus = sessionQuery.data?.status ?? "";
  const terminal = TERMINAL_STATUSES.has(sessionStatus);

  const graphQuery = useQuery({
    queryKey: ["graph", graphId],
    queryFn: ({ signal }) =>
      apiGet<Graph>(`/graphs/${encodeURIComponent(graphId ?? "")}`, {
        signal,
      }),
    enabled: graphId != null,
  });

  const statesQuery = useQuery({
    queryKey: ["graph-node-states", wid, graphId, sid],
    queryFn: ({ signal }) =>
      apiGet<NodeStatesResponse>(
        `/graphs/${encodeURIComponent(graphId ?? "")}/runs/${encodeURIComponent(sid)}/node_states`,
        { signal },
      ),
    enabled: graphId != null,
    // Live feel without a tight poll: 2s while the run is alive, then stop.
    refetchInterval: terminal ? false : 2000,
  });

  // A DISABLED query stays "pending" in v5 until it runs, so the loading
  // gate only counts queries that are actually meant to run.
  const loading =
    (sessionQuery.isPending && sessionQuery.isFetching) ||
    (graphId != null && graphQuery.isPending && graphQuery.isFetching) ||
    (graphId != null && statesQuery.isPending && statesQuery.isFetching);
  if (loading) {
    return (
      <div className="flex flex-col gap-3 p-6" data-testid="graph-loading">
        <Skeleton className="h-8 w-1/4" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }
  const loadError =
    sessionQuery.error ?? graphQuery.error ?? statesQuery.error ?? null;
  if (loadError != null) {
    return (
      <div className="p-4">
        <Banner
          tone="danger"
          title="Could not read the graph run"
          onRetry={() => {
            void sessionQuery.refetch();
            void graphQuery.refetch();
            void statesQuery.refetch();
          }}
        >
          {readRefusal(loadError).message}
        </Banner>
      </div>
    );
  }
  if (graphId == null) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <EmptyState
          heading="This session is not graph-bound"
          guidance="Open a session whose binding is a graph to see its run here."
        />
      </div>
    );
  }

  const graph = graphQuery.data;
  const nodes: GraphNode[] = (graph?.nodes ?? []).map((n) => ({
    id: String(n.id ?? ""),
    kind: String(n.kind ?? ""),
    description: "description" in n ? (n.description as string | null) : null,
  }));
  const edges: GraphEdge[] = (graph?.edges ?? []).map((e) => ({
    kind: e.kind === "static" ? "static" : "conditional",
    from_node: "from_node" in e ? String(e.from_node ?? "") : undefined,
    to_node: "to_node" in e ? String(e.to_node ?? "") : undefined,
    router: "router" in e ? String(e.router ?? "") : undefined,
  }));
  const stateByNode = new Map(
    (statesQuery.data?.items ?? []).map((s) => [s.node_id, s]),
  );

  const layout = computeLayout(nodes, edges);

  const selectedState = selected != null ? stateByNode.get(selected) : null;
  const selectedNode =
    selected != null ? nodes.find((n) => n.id === selected) : null;

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="graph-viewer">
      <div className="flex shrink-0 items-center gap-2 border-b border-border-subtle px-3 py-2">
        <span className="text-[13px] font-medium text-text">Graph run</span>
        <span className="font-mono text-[12px] text-text-muted">{graphId}</span>
        <span className="flex-1" />
        <Button
          variant="ghost"
          size="sm"
          aria-label="Zoom out"
          onClick={() => setZoom((z) => Math.max(0.5, z - 0.25))}
        >
          -
        </Button>
        <span className="w-12 text-center font-mono text-[12px] tabular-nums text-text-muted">
          {Math.round(zoom * 100)}%
        </span>
        <Button
          variant="ghost"
          size="sm"
          aria-label="Zoom in"
          onClick={() => setZoom((z) => Math.min(2, z + 0.25))}
        >
          +
        </Button>
        <Button
          variant="ghost"
          size="sm"
          onClick={() => setZoom(1)}
          data-testid="graph-zoom-reset"
        >
          Reset
        </Button>
      </div>
      <div className="flex min-h-0 flex-1">
        <div className="min-w-0 flex-1 overflow-auto p-4">
          {nodes.length === 0 ? (
            <EmptyState
              heading="This graph has no nodes"
              guidance="The graph definition is empty; add nodes to run it."
            />
          ) : (
            <svg
              width={layout.width * zoom}
              height={layout.height * zoom}
              role="img"
              aria-label="Graph run diagram"
              data-testid="graph-svg"
            >
              <defs>
                <marker
                  id="graph-arrow"
                  viewBox="0 0 10 10"
                  refX="9"
                  refY="5"
                  markerWidth="7"
                  markerHeight="7"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 0 L 10 5 L 0 10 z" fill="var(--text-muted)" />
                </marker>
              </defs>
              <g transform={`scale(${zoom})`}>
                {layout.edges.map((edge, i) => (
                  <line
                    // biome-ignore lint/suspicious/noArrayIndexKey: one graph definition's edges are static per render
                    key={`e-${i}`}
                    x1={edge.x1}
                    y1={edge.y1}
                    x2={edge.x2}
                    y2={edge.y2}
                    stroke="var(--text-muted)"
                    strokeWidth={1.5}
                    strokeDasharray={edge.dashed ? "4 4" : undefined}
                    markerEnd="url(#graph-arrow)"
                  />
                ))}
                {layout.nodes.map((node) => {
                  const state = stateByNode.get(node.id);
                  const status = state?.status ?? "pending";
                  const isSelected = selected === node.id;
                  return (
                    // biome-ignore lint/a11y/useSemanticElements: SVG has no native button element; the graph node is an SVG group
                    <g
                      key={node.id}
                      transform={`translate(${node.x}, ${node.y})`}
                      role="button"
                      tabIndex={0}
                      aria-label={`Node ${node.id}, status ${status}`}
                      onClick={() => setSelected(node.id)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          setSelected(node.id);
                        }
                      }}
                      style={{ cursor: "pointer" }}
                      data-testid={`graph-node-${node.id}`}
                      data-status={status}
                    >
                      <rect
                        width={NODE_W}
                        height={NODE_H}
                        rx={8}
                        className={cn(status === "running" && "graph-running")}
                        fill="var(--bg-2)"
                        stroke={statusStroke(status)}
                        strokeWidth={isSelected ? 2.5 : 1.5}
                      />
                      <text
                        x={NODE_W / 2}
                        y={18}
                        textAnchor="middle"
                        fill="var(--text)"
                        fontSize={12}
                      >
                        {truncate(node.id, 20)}
                      </text>
                      <text
                        x={NODE_W / 2}
                        y={34}
                        textAnchor="middle"
                        fill={statusFill(status)}
                        fontSize={12}
                      >
                        {status}
                      </text>
                    </g>
                  );
                })}
              </g>
            </svg>
          )}
        </div>
        {selected != null ? (
          <aside
            aria-label="Node inspector"
            className="w-[260px] shrink-0 overflow-auto border-l border-border-subtle p-4"
            data-testid="graph-inspector"
          >
            <div className="flex items-center justify-between">
              <p className="truncate font-mono text-[13px] text-text">
                {selected}
              </p>
              <button
                type="button"
                aria-label="Close inspector"
                onClick={() => setSelected(null)}
                className="rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text"
              >
                <X aria-hidden="true" size={14} />
              </button>
            </div>
            <dl className="mt-3 flex flex-col gap-2 text-[13px]">
              <div>
                <dt className="text-text-muted">Kind</dt>
                <dd className="text-text">{selectedNode?.kind ?? "-"}</dd>
              </div>
              <div>
                <dt className="text-text-muted">Status</dt>
                <dd
                  className={cn(
                    "font-medium",
                    statusTextClass(selectedState?.status ?? "pending"),
                  )}
                >
                  {selectedState?.status ?? "pending"}
                </dd>
              </div>
              {selectedState?.iteration != null ? (
                <div>
                  <dt className="text-text-muted">Iteration</dt>
                  <dd className="tabular-nums text-text">
                    {selectedState.iteration}
                  </dd>
                </div>
              ) : null}
              {selectedState?.last_run_at != null ? (
                <div>
                  <dt className="text-text-muted">Last run</dt>
                  <dd className="text-text">{selectedState.last_run_at}</dd>
                </div>
              ) : null}
              {selectedState?.error != null ? (
                <div>
                  <dt className="text-text-muted">Error</dt>
                  <dd className="text-danger">{selectedState.error}</dd>
                </div>
              ) : null}
            </dl>
          </aside>
        ) : null}
      </div>
    </div>
  );
}

// ---- layout --------------------------------------------------------------------

interface LayoutNode {
  id: string;
  x: number;
  y: number;
}
interface LayoutEdge {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  dashed: boolean;
}
interface Layout {
  nodes: LayoutNode[];
  edges: LayoutEdge[];
  width: number;
  height: number;
}

function computeLayout(nodes: GraphNode[], edges: GraphEdge[]): Layout {
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const staticEdges = edges.filter(
    (e) => e.kind === "static" && e.from_node != null && e.to_node != null,
  );

  // Longest-path layering over the static edges (Kahn order). A node with no
  // incoming edge sits at level 0; unreachable/cyclic nodes keep level 0.
  const level = new Map<string, number>();
  const indegree = new Map<string, number>();
  for (const n of nodes) indegree.set(n.id, 0);
  for (const e of staticEdges) {
    if (!byId.has(e.from_node ?? "") || !byId.has(e.to_node ?? "")) continue;
    indegree.set(e.to_node ?? "", (indegree.get(e.to_node ?? "") ?? 0) + 1);
  }
  const queue = nodes.filter((n) => (indegree.get(n.id) ?? 0) === 0);
  for (const n of queue) level.set(n.id, 0);
  while (queue.length > 0) {
    const n = queue.shift();
    if (n == null) break;
    const from = level.get(n.id) ?? 0;
    for (const e of staticEdges) {
      if (e.from_node !== n.id) continue;
      const target = e.to_node ?? "";
      const next = from + 1;
      if ((level.get(target) ?? -1) < next) {
        level.set(target, next);
        const deg = (indegree.get(target) ?? 1) - 1;
        indegree.set(target, deg);
        if (deg === 0) {
          const node = byId.get(target);
          if (node != null) queue.push(node);
        }
      }
    }
  }
  for (const n of nodes) {
    if (!level.has(n.id)) level.set(n.id, 0);
  }

  // Position: one column per level, nodes stacked in definition order.
  const byLevel = new Map<number, GraphNode[]>();
  for (const n of nodes) {
    const lv = level.get(n.id) ?? 0;
    const list = byLevel.get(lv) ?? [];
    list.push(n);
    byLevel.set(lv, list);
  }
  const positions = new Map<string, { x: number; y: number }>();
  let maxWidth = 0;
  const levels = [...byLevel.keys()].sort((a, b) => a - b);
  for (const lv of levels) {
    const list = byLevel.get(lv) ?? [];
    maxWidth = Math.max(maxWidth, list.length);
    list.forEach((n, i) => {
      positions.set(n.id, {
        x: i * (NODE_W + GAP_X),
        y: lv * (NODE_H + GAP_Y),
      });
    });
  }

  const layoutNodes: LayoutNode[] = nodes.map((n) => ({
    id: n.id,
    x: positions.get(n.id)?.x ?? 0,
    y: positions.get(n.id)?.y ?? 0,
  }));

  const layoutEdges: LayoutEdge[] = [];
  for (const e of edges) {
    const from = positions.get(e.from_node ?? "");
    if (from == null) continue;
    if (e.kind === "static") {
      const to = positions.get(e.to_node ?? "");
      if (to == null) continue;
      layoutEdges.push({
        x1: from.x + NODE_W / 2,
        y1: from.y + NODE_H,
        x2: to.x + NODE_W / 2,
        y2: to.y,
        dashed: false,
      });
    } else {
      // A conditional edge points at a router diamond beside its source.
      layoutEdges.push({
        x1: from.x + NODE_W,
        y1: from.y + NODE_H / 2,
        x2: from.x + NODE_W + GAP_X - 8,
        y2: from.y + NODE_H / 2,
        dashed: true,
      });
    }
  }

  const width = maxWidth * (NODE_W + GAP_X) - GAP_X + NODE_W + GAP_X;
  const height =
    (levels.length > 0 ? (levels[levels.length - 1] ?? 0) + 1 : 1) *
      (NODE_H + GAP_Y) -
    GAP_Y +
    NODE_H;
  return { nodes: layoutNodes, edges: layoutEdges, width, height };
}

// ---- status styling ------------------------------------------------------------

function statusStroke(status: string): string {
  switch (status) {
    case "running":
      return "var(--accent)";
    case "waiting":
      return "var(--attention)";
    case "ended":
      return "var(--success)";
    case "failed":
      return "var(--danger)";
    default:
      return "var(--border-control)";
  }
}

function statusFill(status: string): string {
  switch (status) {
    case "running":
      return "var(--accent)";
    case "waiting":
      return "var(--attention)";
    case "ended":
      return "var(--success)";
    case "failed":
      return "var(--danger)";
    default:
      return "var(--text-muted)";
  }
}

function statusTextClass(status: string): string {
  switch (status) {
    case "running":
      return "text-accent";
    case "waiting":
      return "text-attention";
    case "ended":
      return "text-success";
    case "failed":
      return "text-danger";
    default:
      return "text-text-secondary";
  }
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}...` : text;
}
