import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SessionHeader, type SessionRow } from "./SessionHeader";
import { TooltipProvider } from "@/components/ui";
import { apiPatch } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiPatch: vi.fn(),
  };
});

const mockedPatch = vi.mocked(apiPatch);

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
  mockedPatch.mockReset();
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
