import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TraceDrawer } from "./TraceDrawer";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);

// Two turns: turn 0 ran a model call and a tool; turn 1 is empty (no calls).
const TURNS = {
  session_id: "sess-1",
  total_turns: 2,
  turns: [
    {
      turn_no: 0,
      status: "completed",
      duration_ms: 4200,
      llm_calls: 1,
      tool_calls: 1,
      error_count: 0,
      input_tokens: 100,
      output_tokens: 50,
      wait_ms: 0,
    },
    {
      turn_no: 1,
      status: "completed",
      duration_ms: 900,
      llm_calls: 0,
      tool_calls: 0,
      error_count: 0,
      input_tokens: 0,
      output_tokens: 0,
      wait_ms: 0,
    },
  ],
};

const TIMELINE_BUSY = {
  turn_no: 0,
  status: "completed",
  duration_ms: 4200,
  waits: [],
  children: [
    {
      kind: "llm_call",
      seq: 2,
      model: "m-1",
      input_tokens: 100,
      output_tokens: 50,
      duration_ms: 1000,
      status: "ok",
      children: [],
    },
  ],
};

const TIMELINE_EMPTY = {
  turn_no: 1,
  status: "completed",
  duration_ms: 900,
  waits: [],
  children: [],
};

beforeEach(() => {
  mockedGet.mockReset();
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/sessions/sess-1/turns") return TURNS;
    if (path === "/sessions/sess-1/turns/0/timeline") return TIMELINE_BUSY;
    if (path === "/sessions/sess-1/turns/1/timeline") return TIMELINE_EMPTY;
    throw new Error(`unexpected path ${path}`);
  });
});

function renderDrawer(initialTurnNo: number | null = null) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <TraceDrawer
        open
        onClose={() => {}}
        sid="sess-1"
        initialTurnNo={initialTurnNo}
        sessionRunning={false}
      />
    </QueryClientProvider>,
  );
}

describe("TraceDrawer", () => {
  it("picks the newest turn with calls when no turn is pinned", async () => {
    renderDrawer();
    // Turn 0 is the newest populated turn: its tree and summary render.
    await screen.findByText("Model call");
    const select = screen.getByRole("combobox", { name: "Select turn" });
    expect(select.textContent).toContain("Turn 1");
    expect(select.textContent).toContain("completed");
  });

  it("pins initialTurnNo when one is given", async () => {
    renderDrawer(1);
    await screen.findByText(
      "No model or tool calls were recorded for this turn.",
    );
    expect(screen.queryByText("Model call")).not.toBeInTheDocument();
  });

  it("switches turns with the navigator and offers the jump back from an empty turn", async () => {
    renderDrawer();
    await screen.findByText("Model call");

    // Next turn: the empty turn's explicit empty state renders.
    await userEvent.click(screen.getByRole("button", { name: "Next turn" }));
    await screen.findByText(
      "No model or tool calls were recorded for this turn.",
    );

    // The empty state jumps back to the latest active turn.
    await userEvent.click(
      screen.getByRole("button", {
        name: "Jump to latest active turn",
      }),
    );
    await waitFor(() =>
      expect(screen.getByText("Model call")).toBeInTheDocument(),
    );
  });
});
