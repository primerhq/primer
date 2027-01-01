import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SessionHeader, type SessionRow } from "./SessionHeader";
import { TooltipProvider } from "@/components/ui";
import { apiGet, apiPatch } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { drawn } from "@/test/drawn";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiPatch: vi.fn(),
    apiGet: vi.fn(),
  };
});

const mockedPatch = vi.mocked(apiPatch);
const mockedGet = vi.mocked(apiGet);

// The browser answer: no browser running unless a test says otherwise.
let browserRunning = false;

// A minimal session row: the header only reads name/binding/status.
const session = {
  id: "sess-1",
  workspace_id: "ws-1",
  name: "My session",
  status: "running",
  turn_no: 1,
  binding: { kind: "agent", agent_id: "agent-1" },
} as unknown as SessionRow;

function renderHeader() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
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
  return client;
}

beforeEach(() => {
  mockedPatch.mockReset();
  mockedGet.mockReset();
  browserRunning = false;
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/sessions/") && path.endsWith("/browser")) {
      return { running: browserRunning, may_control: true };
    }
    return {};
  });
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

describe("SessionHeader browser button", () => {
  it("shows the browser button when the API says a browser is running", async () => {
    browserRunning = true;
    renderHeader();
    await waitFor(() =>
      expect(screen.getByTestId("open-browser")).toBeInTheDocument(),
    );
  });

  it("hides the browser button when no browser is running", async () => {
    const client = renderHeader();
    await drawn(client, queryKeys.browser("sess-1"));
    expect(screen.queryByTestId("open-browser")).toBeNull();
  });
});
