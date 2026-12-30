// The live turn indicator: ActiveStreamingTurn must render the calm status
// bar during the window between Send and the first streamed token (queued /
// arming / thinking / executing), with NO live parts at all, and stand down
// the moment the row says idle.
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiPost } from "@/api/client";
import { ActiveStreamingTurn, AssistantTurnRow, UserTurnRow } from "./TurnRows";
import { getSessionStore, SessionContext } from "./session-store";

// The retry row's "Retry now" posts to the resume endpoint.
vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiPost: vi.fn(),
  };
});

const mockedPost = vi.mocked(apiPost);

beforeEach(() => {
  mockedPost.mockReset();
  mockedPost.mockResolvedValue({});
});

// A fresh (wid, sid) per test so the module-level store registry never leaks.
let n = 0;
function freshIds(): { wid: string; sid: string } {
  n += 1;
  return { wid: `ws-${n}`, sid: `sess-${n}` };
}

function renderIndicator(wid: string, sid: string, canDecide = true) {
  return render(
    <SessionContext.Provider value={{ wid, sid }}>
      <ActiveStreamingTurn canDecide={canDecide} />
    </SessionContext.Provider>,
  );
}

describe("ActiveStreamingTurn live indicator", () => {
  it("shows a Thinking indicator with no live parts while the turn runs", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
      agentPhase: "thinking",
    });
    renderIndicator(wid, sid);
    const indicator = screen.getByTestId("turn-activity-indicator");
    expect(indicator).toHaveAttribute("role", "status");
    expect(indicator).toHaveTextContent("Thinking...");
    // The streaming container itself is present too.
    expect(screen.getByTestId("active-streaming-turn")).toBeInTheDocument();
  });

  it("shows Queued while an optimistic send is in flight with no phase yet", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "idle",
      sessionStatus: "created",
      turnActiveOptimistic: true,
      agentPhase: null,
    });
    renderIndicator(wid, sid);
    // No phase yet and nothing confirmed by the server: the message is
    // queued, not being processed.
    expect(screen.getByTestId("turn-activity-indicator")).toHaveTextContent(
      "Queued...",
    );
  });

  it("shows Queued for an arming or claimable turn", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "claimable",
      sessionStatus: "created",
    });
    renderIndicator(wid, sid);
    expect(screen.getByTestId("turn-activity-indicator")).toHaveTextContent(
      "Queued...",
    );
  });

  it("shows Running tool while the agent executes a tool call", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
      agentPhase: "executing",
    });
    renderIndicator(wid, sid);
    expect(screen.getByTestId("turn-activity-indicator")).toHaveTextContent(
      "Running tool...",
    );
  });

  it("a lost connection says that it retries", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
      agentPhase: "retrying",
    });
    renderIndicator(wid, sid);
    expect(screen.getByTestId("turn-activity-indicator")).toHaveTextContent(
      "No answer, retrying...",
    );
  });

  it("the wait names the problem and can be ended", async () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
      agentPhase: "retrying",
      retryAt: new Date(Date.now() + 60_000).toISOString(),
      retryReason: "rate_limit",
    });
    renderIndicator(wid, sid);
    const row = screen.getByTestId("retry-row");
    expect(row).toHaveTextContent(
      "the model provider is rate limiting requests",
    );
    expect(row).toHaveTextContent("Next try in");

    await userEvent.click(screen.getByRole("button", { name: "Retry now" }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/resume?retry_only=true`,
        {},
      ),
    );
    await waitFor(() => expect(row).toHaveTextContent("Trying now."));
    // Still there, and focused, for a keyboard.
    const button = screen.getByRole("button", { name: "Retry now" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveFocus();
  });

  it("a person who may only read sees the wait without the button", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
      agentPhase: "retrying",
      retryAt: new Date(Date.now() + 60_000).toISOString(),
      retryReason: "rate_limit",
    });
    renderIndicator(wid, sid, false);
    expect(screen.getByTestId("retry-row")).toHaveTextContent("Next try in");
    expect(
      screen.queryByRole("button", { name: "Retry now" }),
    ).not.toBeInTheDocument();
  });

  it("says that it is trying once the wait is over, and can still be asked", async () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
      agentPhase: "retrying",
      retryAt: new Date(Date.now() + 50).toISOString(),
      retryReason: "rate_limit",
    });
    renderIndicator(wid, sid);
    await waitFor(() =>
      expect(screen.getByTestId("retry-row")).toHaveTextContent("Trying now."),
    );
    // Another wait of the same turn may have a while to go.
    await userEvent.click(screen.getByRole("button", { name: "Retry now" }));
    await waitFor(() => expect(mockedPost).toHaveBeenCalledTimes(1));
  });

  it("a try that was asked for is not asked for twice", async () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
      agentPhase: "retrying",
      retryAt: null,
      retryReason: "rate_limit",
    });
    renderIndicator(wid, sid);
    await userEvent.click(screen.getByRole("button", { name: "Retry now" }));
    expect(mockedPost).not.toHaveBeenCalled();
  });

  it("shows a Working indicator for a running turn with no phase yet", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "running",
    });
    renderIndicator(wid, sid);
    expect(screen.getByTestId("turn-activity-indicator")).toHaveTextContent(
      "Working...",
    );
  });

  it("disappears entirely when the row says idle and nothing is streaming", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "idle",
      sessionStatus: "running",
      agentPhase: null,
      turnActiveOptimistic: false,
    });
    renderIndicator(wid, sid);
    expect(
      screen.queryByTestId("turn-activity-indicator"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("active-streaming-turn")).toBeNull();
  });

  it("disappears when the session has ended", () => {
    const { wid, sid } = freshIds();
    getSessionStore(wid, sid).store.setState({
      turnStatus: "running",
      sessionStatus: "ended",
      agentPhase: "thinking",
    });
    renderIndicator(wid, sid);
    expect(screen.queryByTestId("active-streaming-turn")).toBeNull();
  });
});

describe("UserTurnRow", () => {
  it("keeps the line breaks and the indent of a message", () => {
    render(
      <UserTurnRow
        text={"one\n  two"}
        attachments={[]}
        createdAt="2026-01-01T00:00:00Z"
      />,
    );
    expect(screen.getByText("one two")).toHaveClass("whitespace-pre-wrap");
  });
});

describe("AssistantTurnRow", () => {
  it("keeps the line breaks of an answer", () => {
    render(<AssistantTurnRow text={"one\ntwo"} />);
    expect(
      screen.getByText("one two").closest(".whitespace-pre-line"),
    ).not.toBeNull();
  });
});
