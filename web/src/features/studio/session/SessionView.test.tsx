import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SessionView } from "./SessionView";
import { TooltipProvider } from "@/components/ui";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { resetTabsStore, useTabsStore } from "../tabs/tabs-store";
import type { SessionPendingYieldItem } from "@/api/types";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

// The session's own pending list: one entry per open gate (a graph fan-out
// can park on several at once).
const approvalItem = (
  over: Partial<SessionPendingYieldItem> = {},
): SessionPendingYieldItem => ({
  session_id: "sess-1",
  kind: "approval",
  tool_call_id: "tc-1",
  gate_id: "g-1",
  event_key: "tool_approval:sess-1:tc-1",
  resume_metadata: {
    original_call: {
      id: "tc-1",
      name: "delete_workspace",
      arguments: { id: "ws-1" },
    },
  },
  ...over,
});

const askItem = (
  over: Partial<SessionPendingYieldItem> = {},
): SessionPendingYieldItem => ({
  session_id: "sess-1",
  kind: "ask_user",
  tool_call_id: "tc-ask",
  gate_id: "g-ask",
  event_key: "ask_user:sess-1:tc-ask",
  prompt: "Which environment should I deploy to?",
  resume_metadata: {},
  ...over,
});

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
    if (path === "/sessions/sess-1") return sessionRow;
    return {};
  });
  mockedPost.mockReset();
});

// A smoke test: the whole session surface wires together without crashing and
// reaches the loaded session header.
describe("SessionView smoke", () => {
  it("renders the session header once the session row loads", async () => {
    const answer = mockedGet.getMockImplementation();
    mockedGet.mockImplementation(async (path: string) =>
      path === "/workspaces/ws-1/todos?session_id=sess-1"
        ? {
            workspace: {
              path: "workspace.todo",
              content: "- [ ] T-1 Do it\n",
              size_bytes: 16,
              etag: "e1",
            },
            session: null,
          }
        : answer?.(path),
    );
    mockedPost.mockResolvedValue({ items: [] });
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
    expect(await screen.findByTestId("todo-panel")).toBeInTheDocument();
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

// The session view reads ONE list of every open gate (the session's own
// pending route) and renders one card per entry, so a graph fan-out with two
// approvals open at once shows BOTH, and each answer goes to its own gate.
describe("SessionView open gates", () => {
  function renderSession(items: SessionPendingYieldItem[]) {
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
      if (path === "/sessions/sess-1") return sessionRow;
      if (path === "/workspaces/ws-1/sessions/sess-1/yields/pending")
        return { items };
      return {};
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return render(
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
  }

  it("reads the session's own pending list, not the two single-gate routes", async () => {
    renderSession([approvalItem()]);
    await waitFor(() =>
      expect(screen.getByTestId("session-header")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("gate-card")).toBeInTheDocument(),
    );
    const paths = mockedGet.mock.calls.map((call) => call[0]);
    expect(paths).toContain("/workspaces/ws-1/sessions/sess-1/yields/pending");
    expect(paths.some((p) => p.includes("/tool_approval/pending"))).toBe(false);
    expect(paths.some((p) => p.includes("/ask_user/pending"))).toBe(false);
  });

  it("shows BOTH cards when two gates repeat one tool_call_id", async () => {
    // A graph fan-out: two approvals, one raw call id, distinct gate ids.
    renderSession([
      approvalItem({ gate_id: "g-1", event_key: "tool_approval:sess-1:tc-1" }),
      approvalItem({ gate_id: "g-2", event_key: "tool_approval:sess-1:tc-1" }),
    ]);
    await waitFor(() =>
      expect(screen.getAllByTestId("gate-card")).toHaveLength(2),
    );
  });

  it("shows a pending question's choice labels in the server's shape", async () => {
    // The server sends each choice as {label, description?}; the card must
    // draw the labels (and never render an object as a React child).
    renderSession([
      askItem({
        gate_id: "g-ask",
        resume_metadata: {
          choices: [
            { label: "staging", description: "the test bed" },
            { label: "production" },
          ],
        },
      }),
    ]);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /staging/ }),
      ).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: /production/ }),
    ).toBeInTheDocument();
    expect(screen.getByText("the test bed")).toBeInTheDocument();
  });

  it("an approval answer is posted with its OWN gate id", async () => {
    mockedPost.mockResolvedValue({});
    renderSession([approvalItem({ gate_id: "g-1" })]);
    await waitFor(() =>
      expect(screen.getByTestId("approve-button")).toBeInTheDocument(),
    );
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(mockedPost).toHaveBeenCalledWith(
      "/sessions/sess-1/tool_approval/respond",
      expect.objectContaining({ tool_call_id: "tc-1", gate_id: "g-1" }),
    );
  });

  it("a question answer is posted with its OWN gate id", async () => {
    mockedPost.mockResolvedValue({});
    renderSession([askItem({ gate_id: "g-ask" })]);
    await waitFor(() =>
      expect(screen.getByLabelText("Your answer")).toBeInTheDocument(),
    );
    await userEvent.type(screen.getByLabelText("Your answer"), "staging");
    await userEvent.click(screen.getByText("Send answer"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(mockedPost).toHaveBeenCalledWith(
      "/sessions/sess-1/ask_user/respond",
      expect.objectContaining({ tool_call_id: "tc-ask", gate_id: "g-ask" }),
    );
  });

  it("a 409 on the answer resolves the card calmly and refreshes the list", async () => {
    mockedPost.mockRejectedValue(
      new ApiError({
        status: 409,
        title: "stale",
        extensions: { code: "approval_stale" },
      }),
    );
    renderSession([approvalItem({ gate_id: "g-1" })]);
    await waitFor(() =>
      expect(screen.getByTestId("approve-button")).toBeInTheDocument(),
    );
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByText("Already resolved")).toBeInTheDocument(),
    );
    // The list was refreshed, so the next card (or the empty state) appears.
    await waitFor(() => {
      const paths = mockedGet.mock.calls.map((call) => call[0]);
      expect(
        paths.filter(
          (p) => p === "/workspaces/ws-1/sessions/sess-1/yields/pending",
        ).length,
      ).toBeGreaterThanOrEqual(2);
    });
  });

  it("a 404 gate_not_pending on the answer resolves the card calmly", async () => {
    mockedPost.mockRejectedValue(
      new ApiError({
        status: 404,
        title: "gone",
        extensions: { code: "gate_not_pending" },
      }),
    );
    renderSession([approvalItem({ gate_id: "g-1" })]);
    await waitFor(() =>
      expect(screen.getByTestId("approve-button")).toBeInTheDocument(),
    );
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByText("Already resolved")).toBeInTheDocument(),
    );
  });

  it("a 409 already_decided on the answer resolves the card calmly", async () => {
    // Somebody else answered first: the card goes calm, never an error.
    mockedPost.mockRejectedValue(
      new ApiError({
        status: 409,
        title: "decided",
        extensions: { code: "already_decided" },
      }),
    );
    renderSession([approvalItem({ gate_id: "g-1" })]);
    await waitFor(() =>
      expect(screen.getByTestId("approve-button")).toBeInTheDocument(),
    );
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByText("Already resolved")).toBeInTheDocument(),
    );
  });
});

describe("SessionView's end card", () => {
  it.each([
    ["completed", null, "Session completed", null],
    ["continuation_exhausted", null, "Session completed", null],
    [
      "tool_turn_cap",
      null,
      "Session stopped before it was finished",
      "limit of tool turns",
    ],
    [
      "turn_wall_clock",
      null,
      "Session stopped before it was finished",
      "time limit for one turn",
    ],
    [
      "failed",
      "max_tokens",
      "Session ended: the turn failed",
      "cut off at the agent's own output limit",
    ],
    [
      "failed",
      "fanin_upstream_failed",
      "Session ended: the turn failed",
      "Open the turn's trace",
    ],
    ["workspace_lost", null, "Session ended", "workspace was lost"],
  ])("says %s (%s) in words", async (reason, detail, title, text) => {
    const answer = mockedGet.getMockImplementation();
    mockedGet.mockImplementation(async (path: string) =>
      path === "/sessions/sess-1"
        ? {
            ...sessionRow,
            status: "ended",
            ended_reason: reason,
            ended_detail: detail,
          }
        : answer?.(path),
    );
    mockedPost.mockResolvedValue({ items: [] });
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <TooltipProvider>
          <MemoryRouter initialEntries={["/studio/w/ws-1/s/sess-1"]}>
            <Routes>
              <Route path="/studio/w/:wid/s/:sid" element={<SessionView />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );

    const card = (await screen.findByText(title)).closest(
      '[role="status"], [role="alert"]',
    );
    if (text == null) expect(card?.textContent).toBe(title);
    else expect(card).toHaveTextContent(text);
    for (const code of [reason, detail]) {
      if (code?.includes("_")) expect(card?.textContent).not.toContain(code);
    }
  });
});
