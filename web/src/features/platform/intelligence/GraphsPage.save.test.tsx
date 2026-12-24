import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiGet, apiPut } from "@/api/client";
import { GraphsPage } from "./GraphsPage";
import {
  ACCESS,
  renderPage,
  type Full,
  type Schemas,
} from "../shared/save-test-kit";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

// Nodes and edges are sent as whole objects, so their own fields are not listed
// one by one here; the settings of the graph itself are.
const GRAPH: Full<Omit<Schemas["Graph"], "nodes" | "edges">> & {
  nodes: Array<Record<string, unknown>>;
  edges: Array<Record<string, unknown>>;
} = {
  id: "graph-full",
  description: "Triage",
  access: ACCESS,
  default_priority: 7,
  max_iterations: 5,
  on_max_iterations: "done",
  nodes: [
    { kind: "begin", id: "start", description: "In" },
    {
      kind: "agent",
      id: "work",
      agent_id: "agent-1",
      input_template: "{{ x }}",
    },
    { kind: "end", id: "done" },
  ],
  edges: [
    { kind: "static", from_node: "start", to_node: "work" },
    { kind: "static", from_node: "work", to_node: "done" },
  ],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/graphs/graph-full") return GRAPH;
    return { items: [] };
  });
  vi.mocked(apiPut).mockResolvedValue(GRAPH);
});

async function open() {
  renderPage(<GraphsPage />, "graphs", "/platform/graphs/graph-full");
  return screen.findByDisplayValue("Triage");
}

const save = () =>
  userEvent.click(screen.getByRole("button", { name: /save changes/i }));

async function sentBody() {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe("/graphs/graph-full");
  return body;
}

describe("saving a graph keeps every setting", () => {
  it("sends the row as it was when nothing changed", async () => {
    await open();
    await save();
    expect(await sentBody()).toEqual(GRAPH);
  });

  it("changes only the field that was edited", async () => {
    const description = await open();
    await userEvent.type(description, " bot");
    await save();
    expect(await sentBody()).toEqual({ ...GRAPH, description: "Triage bot" });
  });

  it("clears a node's label and keeps the node's other settings", async () => {
    await open();
    await userEvent.click(screen.getByRole("button", { name: /^start/ }));
    await userEvent.clear(screen.getByDisplayValue("In"));
    await save();
    const [start, ...rest] = GRAPH.nodes;
    expect(await sentBody()).toEqual({
      ...GRAPH,
      nodes: [{ ...start, description: "" }, ...rest],
    });
  });
});
