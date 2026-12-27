import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AgentModelPicker } from "./AgentModelPicker";
import type { SessionRow } from "./SessionHeader";
import { apiGet, apiPost } from "@/api/client";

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

const session = {
  id: "sess-1",
  workspace_id: "ws-1",
  binding: { kind: "agent", agent_id: "agent-1" },
  model_profile_id: "default",
} as unknown as SessionRow;

function renderPicker() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AgentModelPicker session={session} wid="ws-1" sid="sess-1" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedPost.mockReset();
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
    return { items: [] };
  });
  mockedPost.mockResolvedValue({});
});

describe("AgentModelPicker", () => {
  it("names the agent and the profile, and opens the popover", async () => {
    renderPicker();
    const trigger = screen.getByTestId("binding-trigger");
    expect(trigger).toHaveTextContent("agent-1 / default");
    await userEvent.click(trigger);
    expect(screen.getByTestId("binding-popover")).toBeInTheDocument();
  });

  it("closes cleanly via the Cancel button WITHOUT mutating the session", async () => {
    renderPicker();
    await userEvent.click(screen.getByTestId("binding-trigger"));
    await userEvent.click(screen.getByTestId("binding-cancel"));
    await waitFor(() =>
      expect(screen.queryByTestId("binding-popover")).toBeNull(),
    );
    // No binding switch was posted: the session is untouched.
    expect(mockedPost).not.toHaveBeenCalled();
  });

  it("closes cleanly via the Escape key WITHOUT mutating the session", async () => {
    renderPicker();
    await userEvent.click(screen.getByTestId("binding-trigger"));
    await userEvent.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByTestId("binding-popover")).toBeNull(),
    );
    expect(mockedPost).not.toHaveBeenCalled();
  });
});
