import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { apiDelete, apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import {
  Button,
  FormField,
  Input,
  Select,
  Skeleton,
  Textarea,
} from "@/components/ui";
import { ArrowLeft, Plus, Trash2 } from "lucide-react";
import { EntityListPage, useBulkDelete, useEntityPage } from "../shared";

interface GraphNode {
  kind: string;
  id: string;
  description?: string | null;
  agent_id?: string;
  tool_id?: string;
}

interface GraphEdge {
  kind: string;
  from_node: string;
  to_node: string;
}

interface Graph {
  id?: string | null;
  description?: string;
  nodes?: GraphNode[] | null;
  edges?: GraphEdge[] | null;
  max_iterations?: number | null;
}

const NODE_KINDS = [
  "begin",
  "agent",
  "tool_call",
  "end",
  "fan_out",
  "fan_in",
] as const;

// ---- list -----------------------------------------------------------------

function GraphList() {
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<Graph>({ path: "/graphs", search, offset });
  const bulkDelete = useBulkDelete("/graphs");

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <EntityListPage<Graph>
        title="Graphs"
        noun="graphs"
        singular="graph"
        total={page.data?.total ?? null}
        items={page.data?.items ?? []}
        getId={(row) => String(row.id ?? "")}
        loading={page.isLoading}
        error={page.error}
        onRetry={() => page.refetch()}
        onSearch={(q) => {
          setSearch(q);
          setOffset(0);
        }}
        onNew={() => navigate("/platform/graphs/new")}
        columns={[
          {
            key: "graph",
            header: "Graph",
            render: (row) => (
              <span className="flex flex-col gap-0.5">
                <span className="text-[14px] font-medium text-text">
                  {row.id}
                </span>
                {row.description ? (
                  <span className="line-clamp-1 text-[13px] text-text-secondary">
                    {row.description}
                  </span>
                ) : null}
              </span>
            ),
          },
          {
            key: "topology",
            header: "Topology",
            render: (row) => (
              <span className="tabular-nums text-[13px] text-text-secondary">
                {row.nodes?.length ?? 0} nodes · {row.edges?.length ?? 0} edges
              </span>
            ),
          },
          {
            key: "entry",
            header: "Entry",
            hideOnMobile: true,
            render: (row) => {
              const nodes = row.nodes ?? [];
              const entry =
                nodes.find((n) => n.kind === "begin")?.id ?? nodes[0]?.id;
              return entry ? (
                <span className="inline-block rounded-md border border-border-subtle bg-bg-2 px-2 py-0.5 font-mono text-[12px] text-text-secondary">
                  {entry}
                </span>
              ) : (
                <span className="text-[13px] text-text-muted">-</span>
              );
            },
          },
        ]}
        onRowClick={(row) =>
          navigate(
            `/platform/graphs/${encodeURIComponent(String(row.id ?? ""))}`,
          )
        }
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No graphs yet"
        emptyGuidance="A graph wires agents and tools into a directed flow."
      />
    </div>
  );
}

// ---- lightweight SVG layout ---------------------------------------------
//
// A simple layered layout: each node sits at its longest-path depth from the
// sources, ordered within the layer. No external graph library.

function computeLayout(nodes: GraphNode[], edges: GraphEdge[]) {
  const depth = new Map<string, number>();
  const preds = new Map<string, string[]>();
  for (const node of nodes) {
    depth.set(node.id, 0);
    preds.set(node.id, []);
  }
  for (const edge of edges) {
    if (!depth.has(edge.from_node) || !depth.has(edge.to_node)) continue;
    preds.get(edge.to_node)?.push(edge.from_node);
  }
  // Relax depths a few passes (graphs here are small and usually acyclic).
  for (let i = 0; i < nodes.length; i++) {
    let changed = false;
    for (const edge of edges) {
      const from = depth.get(edge.from_node);
      const to = depth.get(edge.to_node);
      if (from == null || to == null) continue;
      if (to < from + 1) {
        depth.set(edge.to_node, from + 1);
        changed = true;
      }
    }
    if (!changed) break;
  }
  const byLayer = new Map<number, string[]>();
  for (const node of nodes) {
    const layer = depth.get(node.id) ?? 0;
    const list = byLayer.get(layer) ?? [];
    list.push(node.id);
    byLayer.set(layer, list);
  }
  const pos = new Map<string, { x: number; y: number }>();
  const colWidth = 160;
  const rowHeight = 72;
  let maxWidth = 0;
  for (const [layer, list] of byLayer) {
    maxWidth = Math.max(maxWidth, layer + 1);
    list.forEach((id, index) => {
      pos.set(id, { x: 40 + layer * colWidth, y: 40 + index * rowHeight });
    });
  }
  const height =
    Math.max(1, ...[...byLayer.values()].map((l) => l.length)) * rowHeight + 80;
  return { pos, width: maxWidth * colWidth + 80, height };
}

function GraphPreview({
  nodes,
  edges,
  selectedId,
  onSelect,
}: {
  nodes: GraphNode[];
  edges: GraphEdge[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const layout = useMemo(() => computeLayout(nodes, edges), [nodes, edges]);
  if (nodes.length === 0) {
    return (
      <p className="text-[13px] text-text-muted">
        This graph has no nodes yet.
      </p>
    );
  }
  return (
    <svg
      width={layout.width}
      height={layout.height}
      role="img"
      aria-label="Graph diagram"
      data-testid="graph-preview"
      className="max-w-full"
    >
      <defs>
        <marker
          id="graph-arrow"
          viewBox="0 0 10 10"
          refX="9"
          refY="5"
          markerWidth="6"
          markerHeight="6"
          orient="auto-start-reverse"
        >
          <path
            d="M 0 0 L 10 5 L 0 10 z"
            fill="currentColor"
            className="text-text-muted"
          />
        </marker>
      </defs>
      {edges.map((edge, i) => {
        const from = layout.pos.get(edge.from_node);
        const to = layout.pos.get(edge.to_node);
        if (!from || !to) return null;
        return (
          <line
            // biome-ignore lint/suspicious/noArrayIndexKey: edges of one graph definition, never reordered
            key={`edge-${i}`}
            x1={from.x + 120}
            y1={from.y + 20}
            x2={to.x}
            y2={to.y + 20}
            stroke="currentColor"
            className="text-border-control"
            markerEnd="url(#graph-arrow)"
          />
        );
      })}
      {nodes.map((node) => {
        const pos = layout.pos.get(node.id);
        if (!pos) return null;
        const isSelected = node.id === selectedId;
        return (
          // biome-ignore lint/a11y/useSemanticElements: SVG has no native button element; the graph node is an SVG group
          <g
            key={node.id}
            transform={`translate(${pos.x}, ${pos.y})`}
            role="button"
            tabIndex={0}
            aria-label={`Node ${node.id}`}
            className="cursor-pointer"
            onClick={() => onSelect(node.id)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") onSelect(node.id);
            }}
          >
            <rect
              width={120}
              height={40}
              rx={8}
              className={
                isSelected
                  ? "fill-accent-dim stroke-accent"
                  : "fill-bg-2 stroke-border-control"
              }
              strokeWidth={1}
            />
            <text
              x={60}
              y={25}
              textAnchor="middle"
              className="fill-text text-[12px]"
            >
              {node.id.length > 16 ? `${node.id.slice(0, 14)}…` : node.id}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

// ---- detail -------------------------------------------------------------

function GraphDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isNew = id === "new";
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [rawMode, setRawMode] = useState(false);
  const [rawJson, setRawJson] = useState("");
  const [newNodeKind, setNewNodeKind] = useState<string>("begin");
  const [newNodeId, setNewNodeId] = useState("");

  const [description, setDescription] = useState("");
  const [nodes, setNodes] = useState<GraphNode[]>([]);
  const [edges, setEdges] = useState<GraphEdge[]>([]);

  const existing = useQuery({
    queryKey: ["platform", "/graphs", id],
    queryFn: ({ signal }) =>
      apiGet<Graph>(`/graphs/${encodeURIComponent(id)}`, { signal }),
    enabled: !isNew,
  });

  useEffect(() => {
    if (isNew) return;
    const row = existing.data;
    if (!row) return;
    setDescription(row.description ?? "");
    setNodes((row.nodes ?? []) as GraphNode[]);
    setEdges((row.edges ?? []) as GraphEdge[]);
  }, [isNew, existing.data]);

  const selectedNode = nodes.find((n) => n.id === selectedNodeId) ?? null;

  const addNode = () => {
    const idValue = newNodeId.trim() || `${newNodeKind}-${nodes.length + 1}`;
    if (nodes.some((n) => n.id === idValue)) return;
    setNodes([...nodes, { kind: newNodeKind, id: idValue }]);
    setNewNodeId("");
    setSelectedNodeId(idValue);
  };

  const updateNode = (nodeId: string, patch: Partial<GraphNode>) => {
    setNodes(nodes.map((n) => (n.id === nodeId ? { ...n, ...patch } : n)));
  };

  const removeNode = (nodeId: string) => {
    setNodes(nodes.filter((n) => n.id !== nodeId));
    setEdges(
      edges.filter((e) => e.from_node !== nodeId && e.to_node !== nodeId),
    );
    if (selectedNodeId === nodeId) setSelectedNodeId(null);
  };

  const addEdge = (from: string, to: string) => {
    if (!from || !to || from === to) return;
    if (
      edges.some(
        (e) => e.from_node === from && e.to_node === to && e.kind === "static",
      )
    )
      return;
    setEdges([...edges, { kind: "static", from_node: from, to_node: to }]);
  };

  const removeEdge = (index: number) => {
    setEdges(edges.filter((_, i) => i !== index));
  };

  const save = async () => {
    setServerError(null);
    setBusy(true);
    try {
      let finalNodes = nodes;
      let finalEdges = edges;
      if (rawMode) {
        const parsed = JSON.parse(rawJson) as {
          nodes?: GraphNode[];
          edges?: GraphEdge[];
        };
        finalNodes = parsed.nodes ?? nodes;
        finalEdges = parsed.edges ?? edges;
      }
      const body: Record<string, unknown> = {
        description: description.trim(),
        nodes: finalNodes,
        edges: finalEdges,
      };
      if (isNew) {
        const created = await apiPost<Graph>("/graphs", body);
        queryClient.invalidateQueries({ queryKey: ["platform", "/graphs"] });
        navigate(
          `/platform/graphs/${encodeURIComponent(String(created.id ?? ""))}`,
          { replace: true },
        );
      } else {
        await apiPut(`/graphs/${encodeURIComponent(id)}`, body);
        queryClient.invalidateQueries({ queryKey: ["platform", "/graphs"] });
        queryClient.invalidateQueries({
          queryKey: ["platform", "/graphs", id],
        });
      }
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setBusy(true);
    try {
      await apiDelete(`/graphs/${encodeURIComponent(id)}`);
      queryClient.invalidateQueries({ queryKey: ["platform", "/graphs"] });
      navigate("/platform/graphs", { replace: true });
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  const toggleRaw = () => {
    if (!rawMode) {
      setRawJson(JSON.stringify({ nodes, edges }, null, 2));
    }
    setRawMode(!rawMode);
  };

  if (!isNew && existing.isLoading) {
    return (
      <div className="flex flex-col gap-3">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <div className="flex items-center gap-3">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => navigate("/platform/graphs")}
        >
          <ArrowLeft aria-hidden="true" size={15} />
          Graphs
        </Button>
        <div className="flex min-w-0 flex-col">
          <h1 className="text-[18px] font-semibold text-text">
            {isNew ? "New graph" : id}
          </h1>
          {!isNew && existing.data?.description ? (
            <span className="line-clamp-1 text-[13px] text-text-secondary">
              {existing.data.description}
            </span>
          ) : null}
        </div>
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <div className="flex flex-col gap-3">
          <FormField label="Description">
            <Input
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </FormField>
          <div
            className="rounded-md border border-border-subtle bg-bg-1 p-3"
            data-testid="graph-canvas"
          >
            <GraphPreview
              nodes={nodes}
              edges={edges}
              selectedId={selectedNodeId}
              onSelect={setSelectedNodeId}
            />
          </div>
          <div className="flex items-center gap-2">
            <Select
              options={NODE_KINDS.map((k) => ({ value: k, label: k }))}
              value={newNodeKind}
              onValueChange={setNewNodeKind}
              aria-label="New node kind"
            />
            <Input
              placeholder="node id"
              aria-label="New node id"
              value={newNodeId}
              onChange={(e) => setNewNodeId(e.target.value)}
            />
            <Button variant="secondary" size="sm" onClick={addNode}>
              <Plus aria-hidden="true" size={14} />
              Add node
            </Button>
          </div>
        </div>

        <div className="flex flex-col gap-3">
          <div className="flex items-center justify-between">
            <h2 className="text-[15px] font-semibold text-text">Nodes</h2>
            <Button variant="ghost" size="sm" onClick={toggleRaw}>
              {rawMode ? "Structured editor" : "Raw JSON"}
            </Button>
          </div>

          {rawMode ? (
            <Textarea
              rows={16}
              className="font-mono text-[13px]"
              aria-label="Graph JSON"
              value={rawJson}
              onChange={(e) => setRawJson(e.target.value)}
            />
          ) : (
            <>
              <ul className="flex flex-col gap-1" aria-label="Nodes">
                {nodes.map((node) => (
                  <li key={node.id} className="flex items-center gap-2">
                    <button
                      type="button"
                      className={`flex-1 rounded-md border px-3 py-1.5 text-left text-[13px] ${
                        node.id === selectedNodeId
                          ? "border-accent bg-accent-dim"
                          : "border-border-subtle bg-bg-1"
                      }`}
                      onClick={() => setSelectedNodeId(node.id)}
                    >
                      <span className="text-text">{node.id}</span>
                      <span className="ml-2 text-text-muted">{node.kind}</span>
                    </button>
                    <Button
                      variant="ghost"
                      size="icon"
                      aria-label={`Delete node ${node.id}`}
                      onClick={() => removeNode(node.id)}
                    >
                      <Trash2 aria-hidden="true" size={14} />
                    </Button>
                  </li>
                ))}
              </ul>

              {selectedNode ? (
                <div
                  className="flex flex-col gap-3 rounded-md border border-border-subtle bg-bg-1 p-3"
                  data-testid="node-inspector"
                >
                  <p className="text-[13px] font-medium text-text">
                    Node: {selectedNode.id}
                  </p>
                  <FormField label="Label">
                    <Input
                      value={selectedNode.description ?? ""}
                      onChange={(e) =>
                        updateNode(selectedNode.id, {
                          description: e.target.value,
                        })
                      }
                    />
                  </FormField>
                  {selectedNode.kind === "agent" ? (
                    <FormField label="Agent">
                      <Input
                        value={selectedNode.agent_id ?? ""}
                        onChange={(e) =>
                          updateNode(selectedNode.id, {
                            agent_id: e.target.value,
                          })
                        }
                      />
                    </FormField>
                  ) : null}
                  {selectedNode.kind === "tool_call" ? (
                    <FormField label="Tool">
                      <Input
                        value={selectedNode.tool_id ?? ""}
                        onChange={(e) =>
                          updateNode(selectedNode.id, {
                            tool_id: e.target.value,
                          })
                        }
                      />
                    </FormField>
                  ) : null}
                </div>
              ) : null}

              <h2 className="text-[15px] font-semibold text-text">Edges</h2>
              <ul className="flex flex-col gap-1" aria-label="Edges">
                {edges.map((edge, i) => (
                  <li
                    // biome-ignore lint/suspicious/noArrayIndexKey: edges of one graph definition, never reordered
                    key={`edge-${i}`}
                    className="flex items-center gap-2 rounded-md border border-border-subtle bg-bg-1 px-3 py-1.5 text-[13px]"
                  >
                    <span className="flex-1 text-text">
                      {edge.from_node} → {edge.to_node}
                      {edge.kind !== "static" ? (
                        <span className="ml-2 text-text-muted">
                          ({edge.kind})
                        </span>
                      ) : null}
                    </span>
                    <Button
                      variant="ghost"
                      size="icon"
                      aria-label={`Delete edge ${edge.from_node} to ${edge.to_node}`}
                      onClick={() => removeEdge(i)}
                    >
                      <Trash2 aria-hidden="true" size={14} />
                    </Button>
                  </li>
                ))}
              </ul>
              <AddEdge nodes={nodes} onAdd={addEdge} />
            </>
          )}

          {serverError ? (
            <p role="alert" className="text-[13px] text-danger">
              {serverError}
            </p>
          ) : null}
          <div className="flex gap-2">
            <Button variant="primary" busy={busy} onClick={save}>
              {isNew ? "Create graph" : "Save changes"}
            </Button>
            {isNew ? null : (
              <Button variant="danger" busy={busy} onClick={remove}>
                Delete
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function AddEdge({
  nodes,
  onAdd,
}: {
  nodes: GraphNode[];
  onAdd: (from: string, to: string) => void;
}) {
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  return (
    <div className="flex items-center gap-2">
      <Select
        options={nodes.map((n) => ({ value: n.id, label: n.id }))}
        value={from}
        onValueChange={setFrom}
        placeholder="from"
        aria-label="Edge from"
      />
      <Select
        options={nodes.map((n) => ({ value: n.id, label: n.id }))}
        value={to}
        onValueChange={setTo}
        placeholder="to"
        aria-label="Edge to"
      />
      <Button variant="secondary" size="sm" onClick={() => onAdd(from, to)}>
        <Plus aria-hidden="true" size={14} />
        Add edge
      </Button>
    </div>
  );
}

export function GraphsPage() {
  const location = useLocation();
  const id =
    location.pathname.replace(/^\/platform\/graphs\/?/, "").split("/")[0] ?? "";
  if (id) return <GraphDetail id={id} />;
  return <GraphList />;
}
