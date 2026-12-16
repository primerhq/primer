import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { StudioLeftRail } from "./StudioLeftRail";
import { TooltipProvider } from "@/components/ui";
import { usePreferences } from "@/stores/preferences";
import type { AuthStatus, PendingYieldsResp, Workspace } from "@/api/types";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

import { apiGet, apiPost } from "@/api/client";

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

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
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedPost.mockReset();
  usePreferences.setState({
    activeWorkspaceId: null,
    expandedWorkspaceIds: {},
  });
  mockedGet.mockImplementation(async (path: string) => {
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
  it("expands a workspace's sessions WITHOUT changing the active workspace", async () => {
    mockedPost.mockResolvedValue({
      items: [
        {
          id: "sess-1",
          workspace_id: "ws-alpha",
          name: "First run",
          status: "running",
          created_at: "2026-01-02T00:00:00Z",
        },
      ],
      total: 1,
    });

    renderRail();
    const chevron = await screen.findByLabelText(
      "Expand workspace Alpha project",
    );
    await userEvent.click(chevron);

    // The session list shows up...
    await waitFor(() =>
      expect(screen.getByText("First run")).toBeInTheDocument(),
    );
    expect(mockedPost).toHaveBeenCalledWith(
      "/sessions/find",
      expect.objectContaining({
        predicate: expect.objectContaining({
          right: { kind: "value", value: "ws-alpha" },
        }),
      }),
      expect.anything(),
    );
    // ...and the active workspace is untouched.
    expect(usePreferences.getState().activeWorkspaceId).toBeNull();
    expect(usePreferences.getState().expandedWorkspaceIds["ws-alpha"]).toBe(
      true,
    );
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
