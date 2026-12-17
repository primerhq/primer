import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SessionView } from "./SessionView";
import { TooltipProvider } from "@/components/ui";
import { ApiError, apiGet } from "@/api/client";
import { resetTabsStore, useTabsStore } from "../tabs/tabs-store";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

const sessionRow = {
  id: "sess-1",
  workspace_id: "ws-1",
  name: "Smoke session",
  status: "running",
  turn_no: 1,
  binding: { kind: "agent", agent_id: "agent-1" },
  usage: {
    total_input_tokens: 1000,
    total_output_tokens: 0,
    last_input_tokens: 1000,
  },
  context_length: 128000,
};

beforeEach(() => {
  mockedGet.mockReset();
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/auth/status") {
      return {
        has_user: true,
        authenticated: true,
        role: "admin",
        username: "op",
        must_change_password: false,
        setup_complete: true,
        setup_missing: [],
      };
    }
    if (path.startsWith("/sessions/sess-1/messages"))
      return { items: [], total: 0 };
    if (
      path.endsWith("/tool_approval/pending") ||
      path.endsWith("/ask_user/pending")
    ) {
      throw new ApiError({ status: 404, title: "nothing pending" });
    }
    if (path === "/sessions/sess-1") return sessionRow;
    return {};
  });
});

// A smoke test: the whole session surface wires together without crashing and
// reaches the loaded session header.
describe("SessionView smoke", () => {
  it("renders the session header once the session row loads", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <MemoryRouter initialEntries={["/studio/w/ws-1/s/sess-1"]}>
            <Routes>
              <Route path="/studio/w/:wid/s/:sid" element={<SessionView />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("session-header")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("session-title")).toHaveTextContent(
      "Smoke session",
    );
  });

  it("syncs the session's real name into the open tab's title", async () => {
    // The tab opens with a generic placeholder title; once the session row
    // loads, the tab bar must show the session's real name.
    resetTabsStore();
    useTabsStore.getState().openTab({
      id: "url-session-sess-1",
      kind: "session",
      workspaceId: "ws-1",
      ref: "sess-1",
      title: "Session sess-1",
    });
    try {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/studio/w/ws-1/s/sess-1"]}>
              <Routes>
                <Route path="/studio/w/:wid/s/:sid" element={<SessionView />} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </QueryClientProvider>,
      );
      await waitFor(() =>
        expect(screen.getByTestId("session-header")).toBeInTheDocument(),
      );
      await waitFor(() => {
        const tab = useTabsStore
          .getState()
          .groups[0]?.tabs.find((t) => t.ref === "sess-1");
        expect(tab?.title).toBe("Smoke session");
      });
    } finally {
      resetTabsStore();
    }
  });

  it("shows the empty state for a session that no longer exists (404)", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/auth/status") {
        return {
          has_user: true,
          authenticated: true,
          role: "admin",
          username: "op",
          must_change_password: false,
          setup_complete: true,
          setup_missing: [],
        };
      }
      if (path === "/sessions/gone")
        throw new ApiError({ status: 404, title: "not found" });
      return {};
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <MemoryRouter initialEntries={["/studio/w/ws-1/s/gone"]}>
            <Routes>
              <Route path="/studio/w/:wid/s/:sid" element={<SessionView />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(
        screen.getByText("This session no longer exists"),
      ).toBeInTheDocument(),
    );
  });
});
