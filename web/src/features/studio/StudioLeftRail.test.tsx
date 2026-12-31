import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { StudioLeftRail } from "./StudioLeftRail";
import { TooltipProvider } from "@/components/ui";
import { usePreferences } from "@/stores/preferences";
import { treeRow } from "@/test/session-tree";
import type {
  AuthStatus,
  PendingYieldsResp,
  SessionTreeRow,
  Workspace,
} from "@/api/types";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
  };
});

import { apiGet } from "@/api/client";

const mockedGet = vi.mocked(apiGet);
let sessions: SessionTreeRow[] = [];
let older = 0;

// What the rail is routed to, so a test can read where a click went.
function CurrentPath() {
  const { pathname } = useLocation();
  return <p data-testid="path">{pathname}</p>;
}

async function expandAlpha() {
  renderRail();
  await userEvent.click(
    await screen.findByLabelText("Expand workspace Alpha project"),
  );
}

const workspace: Workspace = {
  id: "ws-alpha",
  name: "Alpha project",
  template_id: "tpl-1",
  provider_id: "prov-1",
  created_at: "2026-01-01T00:00:00Z",
  phase: "running",
  retention: "throwaway",
  last_probe_ok: true,
  runtime_meta: { url: "", token: "" },
  terminal_user_access: false,
  access: {
    owners: ["user-1"],
    grants: {},
    public: false,
    public_tools: [],
    members: [],
    rev: 0,
  },
};

function renderRail() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TooltipProvider>
          <StudioLeftRail />
          <CurrentPath />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  sessions = [];
  older = 0;
  usePreferences.setState({
    activeWorkspaceId: null,
    expandedWorkspaceIds: {},
    openedSessionIds: {},
  });
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/workspaces/ws-alpha/session_tree") {
      return { items: sessions, older };
    }
    if (path.startsWith("/workspaces")) {
      return { items: [workspace], total: 1 };
    }
    if (path === "/yields/pending") {
      return { items: [], total: 0 } satisfies PendingYieldsResp;
    }
    if (path === "/auth/status") {
      return {
        has_user: true,
        authenticated: true,
        role: "admin",
        username: "op",
        must_change_password: false,
        setup_complete: true,
        principal: {
          type: "user",
          id: "user-1",
          display: "op",
          source: "local",
        },
      } satisfies AuthStatus;
    }
    throw new Error(`unexpected apiGet ${path}`);
  });
});

describe("StudioLeftRail", () => {
  it("always renders the Needs you section, even when nothing is pending", async () => {
    // The default mock answers an EMPTY pending-yields queue: the section,
    // its calm empty line, and the New session button must all still render.
    renderRail();
    expect(await screen.findByText("Needs you")).toBeInTheDocument();
    expect(screen.getByText("All caught up")).toBeInTheDocument();
    expect(screen.getByLabelText("New session")).toBeInTheDocument();
  });

  it.each<[string, Partial<SessionTreeRow>, string, string]>([
    ["an idle session", {}, "Idle", "bg-text-muted"],
    [
      "one that waits for a person",
      { needs_person: true },
      "Needs attention",
      "bg-attention",
    ],
    ["a turn in flight", { session_state: "running" }, "Running", "bg-success"],
    [
      "a paused one",
      { status: "paused", session_state: "parked" },
      "Paused",
      "bg-info",
    ],
    [
      "a failed one",
      { session_state: "ended", ended_reason: "failed" },
      "Failed",
      "bg-danger",
    ],
  ])("marks %s", async (_, over, label, tone) => {
    sessions = [treeRow("sess-1", over)];
    await expandAlpha();
    const dot = await screen.findByRole("img", { name: label });
    expect(dot.className).toContain(tone);
  });

  it("draws the tree of a workspace WITHOUT changing the active one", async () => {
    sessions = [
      treeRow("sess-1", {
        name: "Plan the release",
        below: { total: 2, running: 1, needs_person: 1 },
      }),
      treeRow("sess-2", {
        name: "Write the notes",
        parent_session_id: "sess-1",
        workspace_id: "ws-beta",
        workspace_name: "Beta project",
      }),
    ];
    await expandAlpha();

    expect(await screen.findByText("Plan the release")).toBeInTheDocument();
    expect(
      screen.getByText("2 sessions, 1 working, 1 needs you"),
    ).toBeInTheDocument();
    // The session in the other workspace is a link, not a second row of it.
    const link = screen.getByTestId("tree-link");
    expect(link).toHaveTextContent("Write the notes");
    expect(link).toHaveTextContent("Beta project");
    expect(link).toHaveAttribute("aria-selected", "false");
    expect(link).not.toHaveAttribute("aria-expanded");
    expect(usePreferences.getState().activeWorkspaceId).toBeNull();
    expect(usePreferences.getState().expandedWorkspaceIds["ws-alpha"]).toBe(
      true,
    );
  });

  it("a session started from another workspace says so", async () => {
    sessions = [
      treeRow("sess-3", {
        name: "Check the build",
        parent_session_id: "far",
        parent_name: "Default",
        parent_workspace_id: "ws-beta",
        parent_workspace_name: "Beta project",
      }),
    ];
    await expandAlpha();
    expect(await screen.findByTestId("tree-starter")).toHaveTextContent(
      "from Default in Beta project",
    );
  });

  it("opening a link opens the session in the other workspace and expands it", async () => {
    sessions = [
      treeRow("sess-1"),
      treeRow("sess-2", {
        name: "Write the notes",
        parent_session_id: "sess-1",
        workspace_id: "ws-beta",
        workspace_name: "Beta project",
      }),
    ];
    await expandAlpha();

    await userEvent.click(await screen.findByTestId("tree-link"));

    expect(await screen.findByTestId("path")).toHaveTextContent(
      "/studio/w/ws-beta/s/sess-2",
    );
    expect(usePreferences.getState().expandedWorkspaceIds["ws-beta"]).toBe(
      true,
    );
  });

  it("a fold of four opens the workspace, expands it and makes it active", async () => {
    sessions = [
      treeRow("sess-1"),
      ...["sess-2", "sess-3", "sess-4", "sess-5"].map((id) =>
        treeRow(id, {
          parent_session_id: "sess-1",
          workspace_id: "ws-beta",
          workspace_name: "Beta project",
        }),
      ),
    ];
    await expandAlpha();

    const link = await screen.findByTestId("tree-link");
    expect(link).toHaveTextContent("4 sessions");
    await userEvent.click(link);

    expect(await screen.findByTestId("path")).toHaveTextContent(
      /^\/studio\/w\/ws-beta$/,
    );
    expect(usePreferences.getState().expandedWorkspaceIds["ws-beta"]).toBe(
      true,
    );
    expect(usePreferences.getState().activeWorkspaceId).toBe("ws-beta");
  });

  it("a starter opens the session that started it", async () => {
    sessions = [
      treeRow("sess-3", {
        name: "Check the build",
        parent_session_id: "far",
        parent_name: "Default",
        parent_workspace_id: "ws-beta",
        parent_workspace_name: "Beta project",
      }),
    ];
    await expandAlpha();

    await userEvent.click(await screen.findByTestId("tree-starter"));

    expect(await screen.findByTestId("path")).toHaveTextContent(
      "/studio/w/ws-beta/s/far",
    );
  });

  it("says how many sessions of the workspace are not shown", async () => {
    sessions = [treeRow("sess-1")];
    older = 10;
    await expandAlpha();
    expect(
      await screen.findByText("10 older sessions are not shown"),
    ).toBeInTheDocument();
  });

  it.each([
    [true, 1],
    [false, 0],
  ])("offers to delete only where allowed (%s)", async (deletable, shown) => {
    sessions = [treeRow("sess-1", { name: "First run", deletable })];
    await expandAlpha();
    fireEvent.contextMenu(await screen.findByRole("treeitem"));
    await waitFor(() =>
      expect(screen.getByText("Copy session ID")).toBeInTheDocument(),
    );
    expect(screen.queryAllByText("Delete session")).toHaveLength(shown);
  });

  it("offers a multiplexed chat only where there is something below", async () => {
    sessions = [
      treeRow("sess-1", {
        name: "Has below",
        below: { total: 2, running: 0, needs_person: 0 },
      }),
      treeRow("sess-2", { name: "Nothing below" }),
    ];
    await expandAlpha();

    fireEvent.contextMenu(
      await screen.findByRole("treeitem", { name: /Has below/ }),
    );
    await waitFor(() =>
      expect(screen.getByText("Multiplexed Chat")).toBeInTheDocument(),
    );
    await userEvent.click(screen.getByText("Multiplexed Chat"));
    expect(await screen.findByTestId("path")).toHaveTextContent(
      "/studio/w/ws-alpha/m/sess-1",
    );

    fireEvent.contextMenu(
      screen.getByRole("treeitem", { name: /Nothing below/ }),
    );
    await waitFor(() =>
      expect(screen.getByText("Copy session ID")).toBeInTheDocument(),
    );
    expect(screen.queryByText("Multiplexed Chat")).not.toBeInTheDocument();
  });

  it("never shows internal jargon for pending items", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.startsWith("/workspaces")) {
        return { items: [workspace], total: 1 };
      }
      if (path === "/yields/pending") {
        return {
          items: [
            {
              workspace_id: "ws-alpha",
              session_id: "sess-9",
              session_name: "Waiting one",
              kind: "approval",
            },
            {
              workspace_id: "ws-alpha",
              session_id: "sess-10",
              session_name: "Asked one",
              kind: "ask",
            },
          ],
          total: 2,
        };
      }
      if (path === "/auth/status") {
        return {
          has_user: true,
          authenticated: true,
          role: "admin",
          username: "op",
          must_change_password: false,
          setup_complete: true,
        } satisfies AuthStatus;
      }
      throw new Error(`unexpected apiGet ${path}`);
    });

    renderRail();
    expect(await screen.findByText("Needs your approval")).toBeInTheDocument();
    expect(screen.getByText("Waiting for your input")).toBeInTheDocument();

    const text = document.body.textContent ?? "";
    expect(text).not.toContain("parked on you");
    expect(text).not.toContain("ask_user");
    expect(text).not.toContain("Create parked");
  });
});
