import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { AgentsPage } from "./AgentsPage";
import { ApiError, apiGet, apiPost, apiPut, apiDelete } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
    apiPut: vi.fn(),
    apiDelete: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);
const mockedPut = vi.mocked(apiPut);
const mockedDelete = vi.mocked(apiDelete);

function LocationDisplay() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname}</div>;
}

function renderAt(path: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/platform/agents/*" element={<AgentsPage />} />
          <Route path="*" element={<LocationDisplay />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/model_profiles/choices")) {
      return {
        items: [{ id: "prof-1", description: "Default", kind: "single" }],
      };
    }
    if (path.startsWith("/tools")) {
      return {
        items: [
          {
            id: "search",
            tools: [{ scoped_id: "search__find", description: "Find things" }],
          },
        ],
      };
    }
    if (path.startsWith("/agents/")) {
      return {
        id: "agent-1",
        description: "Support agent",
        model: { profile_id: "prof-1" },
        system_prompt: ["Be helpful."],
        tools: [],
      };
    }
    if (path.startsWith("/agents")) {
      return {
        items: [
          {
            id: "agent-1",
            description: "Support agent",
            model: { profile_id: "prof-1" },
          },
        ],
        total: 1,
      };
    }
    return { items: [], total: 0 };
  });
  mockedPost.mockResolvedValue({ items: [] });
  mockedPut.mockResolvedValue({});
  mockedDelete.mockResolvedValue(undefined);
});

describe("AgentsPage list", () => {
  it("renders the agent list", async () => {
    renderAt("/platform/agents");
    expect(await screen.findByText("Support agent")).toBeInTheDocument();
  });

  it("shows the agent id as the primary label with the description as a subtitle", async () => {
    renderAt("/platform/agents");
    // The id is the bold primary label...
    expect(await screen.findByText("agent-1")).toBeInTheDocument();
    // ...and the description renders underneath as a muted subtitle.
    expect(screen.getByText("Support agent")).toBeInTheDocument();
  });

  it("marks the primer agent as default", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.startsWith("/agents")) {
        return {
          items: [
            {
              id: "primer",
              description: "Default agent",
              model: { profile_id: "prof-1" },
            },
          ],
          total: 1,
        };
      }
      return { items: [], total: 0 };
    });
    renderAt("/platform/agents");
    expect(await screen.findByText("primer")).toBeInTheDocument();
    expect(screen.getByText("default")).toBeInTheDocument();
  });
});

describe("AgentsPage detail form", () => {
  it("surfaces a zod validation error when the description is empty", async () => {
    renderAt("/platform/agents/agent-1");
    const description = await screen.findByDisplayValue("Support agent");
    await userEvent.clear(description);
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );
    expect(
      await screen.findByText("Description is required"),
    ).toBeInTheDocument();
    expect(mockedPut).not.toHaveBeenCalled();
  });

  it("preserves input and shows an inline refusal on a 422", async () => {
    mockedPut.mockRejectedValue(
      new ApiError({
        status: 422,
        title: "Data is incomplete",
        detail: "The server refused the change",
        extensions: {},
      }),
    );
    renderAt("/platform/agents/agent-1");
    const description = await screen.findByDisplayValue("Support agent");
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );
    // The refusal renders inline and the dialog/field keeps its value.
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(description).toHaveValue("Support agent");
  });
});

describe("AgentsPage sessions", () => {
  it("links a bound session into the studio", async () => {
    mockedPost.mockImplementation(async (path: string) => {
      if (path.startsWith("/sessions/find")) {
        return {
          items: [
            {
              id: "sess-1",
              workspace_id: "ws-1",
              name: "Chat",
              status: "running",
            },
          ],
        };
      }
      return { items: [] };
    });
    renderAt("/platform/agents/agent-1");
    await userEvent.click(await screen.findByRole("tab", { name: "Sessions" }));
    const sessionButton = await screen.findByRole("button", { name: /chat/i });
    await userEvent.click(sessionButton);
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/studio/w/ws-1/s/sess-1",
      ),
    );
  });
});
