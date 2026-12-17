import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ApprovalsPage } from "./ApprovalsPage";
import { apiGet, apiPost, apiPut, apiDelete } from "@/api/client";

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

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/platform/approvals"]}>
        <Routes>
          <Route path="/platform/approvals/*" element={<ApprovalsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/tool_approval/records")) {
      return {
        kind: "offset",
        offset: 0,
        length: 1,
        total: 1,
        items: [
          {
            id: "rec-1",
            tool_name: "delete_workspace",
            decision: "approved",
            decided_at: "2026-12-17T00:00:00Z",
            session_id: "sess-1",
            workspace_id: "ws-1",
          },
        ],
      };
    }
    if (path.startsWith("/tool_approval_policies")) {
      return {
        items: [
          {
            id: "pol-1",
            toolset_id: "workspaces",
            tool_name: "delete_workspace",
            enabled: true,
            approval: { type: "required" },
          },
        ],
        total: 1,
      };
    }
    return { items: [], total: 0 };
  });
  mockedPost.mockResolvedValue({});
  mockedPut.mockResolvedValue({});
  mockedDelete.mockResolvedValue(undefined);
});

describe("ApprovalsPage", () => {
  it("renders the policies tab by default", async () => {
    renderPage();
    expect(
      await screen.findByRole("tab", { name: "Policies" }),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("tab", { name: "Decisions Audit" }),
    ).toBeInTheDocument();
    // The policy row renders.
    expect(await screen.findByText(/delete_workspace/)).toBeInTheDocument();
  });

  it("switches to the Decisions Audit tab and renders server-paginated records", async () => {
    renderPage();
    await userEvent.click(
      await screen.findByRole("tab", { name: "Decisions Audit" }),
    );
    // The record renders from the server-paginated endpoint.
    expect(await screen.findByText(/approved/)).toBeInTheDocument();
    // The records endpoint is called with server-side pagination params.
    await waitFor(() => {
      const recordsCall = mockedGet.mock.calls.find(([path]) =>
        path.startsWith("/tool_approval/records"),
      );
      expect(recordsCall).toBeDefined();
      expect(recordsCall?.[0]).toContain("offset=");
      expect(recordsCall?.[0]).toContain("length=");
    });
  });

  it("makes NO per-session pending fetches (no N+1)", async () => {
    renderPage();
    await userEvent.click(
      await screen.findByRole("tab", { name: "Decisions Audit" }),
    );
    await screen.findByText(/approved/);
    // No call should hit a per-session pending endpoint.
    const sessionPendingCalls = mockedGet.mock.calls.filter(([path]) =>
      /\/sessions\/.*pending/.test(path),
    );
    expect(sessionPendingCalls).toHaveLength(0);
  });

  it("creates a policy", async () => {
    renderPage();
    await userEvent.click(
      await screen.findByRole("button", { name: /new policy/i }),
    );
    const sheet = await screen.findByRole("dialog");
    await userEvent.type(
      within(sheet).getByLabelText(/toolset/i),
      "workspaces",
    );
    await userEvent.type(
      within(sheet).getByLabelText(/tool name/i),
      "delete_workspace",
    );
    await userEvent.click(
      within(sheet).getByRole("button", { name: /create policy/i }),
    );
    await waitFor(() => {
      expect(mockedPost).toHaveBeenCalledWith(
        "/tool_approval_policies",
        expect.objectContaining({
          toolset_id: "workspaces",
          tool_name: "delete_workspace",
        }),
      );
    });
  });

  it("deletes a policy after confirmation", async () => {
    renderPage();
    await userEvent.click(await screen.findByLabelText("Select pol-1"));
    await userEvent.click(
      screen.getByRole("button", { name: /delete selected/i }),
    );
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(
      within(dialog).getByRole("button", { name: /^delete$/i }),
    );
    await waitFor(() => {
      expect(mockedDelete).toHaveBeenCalledWith(
        "/tool_approval_policies/pol-1",
      );
    });
  });
});
