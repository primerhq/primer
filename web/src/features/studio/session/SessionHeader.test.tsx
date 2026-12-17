import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SessionHeader, type SessionRow } from "./SessionHeader";
import { TooltipProvider } from "@/components/ui";
import { apiGet, apiPatch, apiPost } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
    apiPatch: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);
const mockedPatch = vi.mocked(apiPatch);

// A minimal session row: the header only reads name/binding/usage/status.
const session = {
  id: "sess-1",
  workspace_id: "ws-1",
  name: "My session",
  status: "running",
  turn_no: 1,
  binding: { kind: "agent", agent_id: "agent-1" },
  usage: {
    total_input_tokens: 42_000,
    total_output_tokens: 0,
    last_input_tokens: 42_000,
  },
  context_length: 128_000,
} as unknown as SessionRow;

function renderHeader() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TooltipProvider>
          <SessionHeader
            session={session}
            wid="ws-1"
            sid="sess-1"
            canWrite
            traceOpen={false}
            onTraceToggle={() => undefined}
          />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedPost.mockReset();
  mockedPatch.mockReset();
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
    if (path.startsWith("/agents") || path.startsWith("/model_profiles")) {
      return { items: [] };
    }
    return {};
  });
  mockedPost.mockResolvedValue({});
});

describe("SessionHeader inline rename", () => {
  it("renames via PATCH /workspaces/{wid}/sessions/{sid} (never PUT)", async () => {
    mockedPatch.mockResolvedValue({});
    renderHeader();
    await userEvent.click(screen.getByTestId("session-title"));
    const input = screen.getByTestId("rename-input");
    await userEvent.clear(input);
    await userEvent.type(input, "Renamed session");
    await userEvent.keyboard("{Enter}");
    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith(
        "/workspaces/ws-1/sessions/sess-1",
        { name: "Renamed session" },
      ),
    );
    expect(screen.queryByTestId("rename-input")).toBeNull();
  });

  it("does not call the rename route when the name is unchanged", async () => {
    renderHeader();
    await userEvent.click(screen.getByTestId("session-title"));
    await userEvent.keyboard("{Enter}");
    await waitFor(() =>
      expect(screen.queryByTestId("rename-input")).toBeNull(),
    );
    expect(mockedPatch).not.toHaveBeenCalled();
  });
});

describe("SessionHeader agent/model popover", () => {
  it("opens the popover", async () => {
    renderHeader();
    await userEvent.click(screen.getByTestId("binding-trigger"));
    expect(screen.getByTestId("binding-popover")).toBeInTheDocument();
  });

  it("closes cleanly via the Cancel button WITHOUT mutating the session", async () => {
    renderHeader();
    await userEvent.click(screen.getByTestId("binding-trigger"));
    expect(screen.getByTestId("binding-popover")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("binding-cancel"));
    await waitFor(() =>
      expect(screen.queryByTestId("binding-popover")).toBeNull(),
    );
    // No binding switch was posted: the session is untouched.
    expect(mockedPost).not.toHaveBeenCalled();
  });

  it("closes cleanly via the Escape key WITHOUT mutating the session", async () => {
    renderHeader();
    await userEvent.click(screen.getByTestId("binding-trigger"));
    expect(screen.getByTestId("binding-popover")).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByTestId("binding-popover")).toBeNull(),
    );
    expect(mockedPost).not.toHaveBeenCalled();
  });
});
