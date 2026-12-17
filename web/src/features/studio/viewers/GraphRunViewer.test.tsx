import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { GraphRunViewer } from "./GraphRunViewer";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

function renderViewer() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <GraphRunViewer wid="ws-1" sid="sess-1" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/sessions/sess-1") {
      return {
        id: "sess-1",
        workspace_id: "ws-1",
        status: "running",
        binding: { kind: "graph", graph_id: "graph-1" },
      };
    }
    if (path === "/graphs/graph-1") {
      return {
        id: "graph-1",
        description: "demo",
        nodes: [
          { kind: "begin", id: "begin" },
          { kind: "agent", id: "worker" },
          { kind: "end", id: "finish" },
        ],
        edges: [
          { kind: "static", from_node: "begin", to_node: "worker" },
          { kind: "static", from_node: "worker", to_node: "finish" },
        ],
      };
    }
    if (path.includes("/node_states")) {
      return {
        items: [
          { node_id: "begin", kind: "begin", status: "ended" },
          { node_id: "worker", kind: "agent", status: "running" },
          { node_id: "finish", kind: "end", status: "pending" },
        ],
        run_id: "sess-1",
        graph_id: "graph-1",
      };
    }
    return {};
  });
});

describe("GraphRunViewer", () => {
  it("renders the DAG as SVG with one node per graph node", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("graph-viewer")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("graph-svg")).toBeInTheDocument();
    expect(screen.getByTestId("graph-node-begin")).toBeInTheDocument();
    expect(screen.getByTestId("graph-node-worker")).toBeInTheDocument();
    expect(screen.getByTestId("graph-node-finish")).toBeInTheDocument();
  });

  it("carries each node's run status", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("graph-node-worker")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("graph-node-begin")).toHaveAttribute(
      "data-status",
      "ended",
    );
    expect(screen.getByTestId("graph-node-worker")).toHaveAttribute(
      "data-status",
      "running",
    );
    expect(screen.getByTestId("graph-node-finish")).toHaveAttribute(
      "data-status",
      "pending",
    );
  });

  it("draws directed edges with arrowheads", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("graph-viewer")).toBeInTheDocument(),
    );
    const svg = screen.getByTestId("graph-svg");
    const lines = svg.querySelectorAll("line");
    expect(lines.length).toBe(2);
    expect(svg.querySelector("marker")).toBeDefined();
    for (const line of lines) {
      expect(line.getAttribute("marker-end")).toBe("url(#graph-arrow)");
    }
  });

  it("clicking a node opens the inspector with its status", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("graph-node-worker")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("graph-inspector")).toBeNull();
    await userEvent.click(screen.getByTestId("graph-node-worker"));
    const inspector = screen.getByTestId("graph-inspector");
    expect(inspector).toBeInTheDocument();
    expect(inspector.textContent).toContain("worker");
    expect(inspector.textContent).toContain("running");
    expect(inspector.textContent).toContain("agent");
  });

  it("explains honestly when the session is not graph-bound", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/sessions/sess-1") {
        return {
          id: "sess-1",
          workspace_id: "ws-1",
          status: "running",
          binding: { kind: "agent", agent_id: "agent-1" },
        };
      }
      return {};
    });
    renderViewer();
    await waitFor(() =>
      expect(
        screen.getByText("This session is not graph-bound"),
      ).toBeInTheDocument(),
    );
  });
});
