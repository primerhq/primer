import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ToolsPage } from "./ToolsPage";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ToolsPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockResolvedValue({
    items: [
      {
        id: "collections",
        label: "Collections",
        builtin: true,
        available: true,
        tools: [
          {
            id: "search",
            scoped_id: "collections__search",
            description: "Search the knowledge base",
            input_schema: { type: "object" },
          },
        ],
      },
      {
        id: "mcp-1",
        label: "mcp-1",
        builtin: false,
        available: true,
        tools: [
          {
            id: "deploy",
            scoped_id: "mcp-1__deploy",
            description: "Deploy the app",
            input_schema: {},
          },
        ],
      },
    ],
  });
});

describe("ToolsPage", () => {
  it("renders the tool catalogue with names and descriptions", async () => {
    renderPage();
    expect(await screen.findByText("search")).toBeInTheDocument();
    expect(screen.getByText("Deploy the app")).toBeInTheDocument();
  });

  it("filters the catalogue as the operator types", async () => {
    renderPage();
    await screen.findByText("search");
    await userEvent.type(screen.getByLabelText("Filter tools"), "deploy");
    expect(screen.getByText("deploy")).toBeInTheDocument();
    expect(screen.queryByText("Search the knowledge base")).toBeNull();
  });

  it("leaks no internal jargon into the copy", async () => {
    renderPage();
    await screen.findByText("search");
    const text = document.body.textContent ?? "";
    expect(text).not.toContain("exposable (rbac)");
    expect(text).not.toContain("generated /");
    expect(text).not.toContain("reviewed skips");
    expect(text).not.toContain("scoped id");
  });

  it("expands a tool to reveal its parameter schema", async () => {
    renderPage();
    const toolButton = await screen.findByRole("button", { name: /search/i });
    await userEvent.click(toolButton);
    expect(screen.getByTestId("tool-schema")).toBeInTheDocument();
  });
});

describe("ToolsPage accordions", () => {
  it("opens only the first group for a large catalogue and expands/collapses on demand", async () => {
    const items = ["alpha", "beta", "gamma"].map((name) => ({
      id: name,
      label: name,
      builtin: true,
      available: true,
      tools: Array.from({ length: 10 }, (_, i) => ({
        id: `${name}-tool-${i}`,
        description: `Tool ${i} of ${name}`,
        input_schema: { type: "object" },
      })),
    }));
    mockedGet.mockResolvedValue({ items });
    renderPage();

    // 30 tools (> 25) with no filter: only the first group is open, so its
    // tools render and the other groups' tools stay collapsed.
    expect(await screen.findByText("alpha-tool-0")).toBeInTheDocument();
    expect(screen.queryByText("beta-tool-0")).toBeNull();
    expect(screen.queryByText("gamma-tool-0")).toBeNull();

    // Expand all reveals every group's tools.
    await userEvent.click(screen.getByRole("button", { name: /expand all/i }));
    expect(screen.getByText("beta-tool-0")).toBeInTheDocument();
    expect(screen.getByText("gamma-tool-0")).toBeInTheDocument();

    // Collapse all hides them again.
    await userEvent.click(
      screen.getByRole("button", { name: /collapse all/i }),
    );
    expect(screen.queryByText("beta-tool-0")).toBeNull();
    expect(screen.queryByText("alpha-tool-0")).toBeNull();
  });
});
