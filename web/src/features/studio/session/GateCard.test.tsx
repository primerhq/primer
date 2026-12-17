import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { GateCard, type GateInfo } from "./GateCard";
import { ApiError, apiPost } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiPost: vi.fn(),
  };
});

const mockedPost = vi.mocked(apiPost);

const approvalGate: GateInfo = {
  kind: "approval",
  tool_call_id: "tc-1",
  gate_id: "g-1",
  tool_name: "run_shell",
  arguments: { command: "rm -rf /tmp/x" },
};

const askGate: GateInfo = {
  kind: "ask",
  tool_call_id: "tc-2",
  gate_id: "g-2",
  prompt: "Which environment should I deploy to?",
};

const choicesGate: GateInfo = {
  kind: "ask",
  tool_call_id: "tc-3",
  gate_id: "g-3",
  prompt: "Pick an environment",
  choices: ["staging", "production"],
};

beforeEach(() => {
  mockedPost.mockReset();
});

describe("GateCard approval flow (the stuck-dialog fix)", () => {
  it("opens the feedback box on 'Reject with feedback'", async () => {
    render(
      <GateCard
        gate={approvalGate}
        sessionId="sess-42"
        canDecide
        onResolved={() => undefined}
      />,
    );
    await userEvent.click(screen.getByTestId("reject-feedback-toggle"));
    expect(screen.getByLabelText("Reason for rejecting")).toBeInTheDocument();
  });

  it("clicking Approve while reject-feedback is open cancels feedback mode and approves (never stuck)", async () => {
    mockedPost.mockResolvedValue({});
    render(
      <GateCard
        gate={approvalGate}
        sessionId="sess-42"
        canDecide
        onResolved={() => undefined}
      />,
    );
    // Open feedback mode...
    await userEvent.click(screen.getByTestId("reject-feedback-toggle"));
    expect(screen.getByLabelText("Reason for rejecting")).toBeInTheDocument();
    // ...then Approve: it stays enabled and submits the approval immediately.
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(screen.getByText("Approved")).toBeInTheDocument();
    expect(mockedPost).toHaveBeenCalledTimes(1);
    expect(mockedPost).toHaveBeenCalledWith(
      "/sessions/sess-42/tool_approval/respond",
      expect.objectContaining({
        tool_call_id: "tc-1",
        decision: "approved",
        gate_id: "g-1",
      }),
    );
  });

  it("submits once, collapses to 'Approved', and invalidates on resolve", async () => {
    const onResolved = vi.fn();
    mockedPost.mockResolvedValue({});
    render(
      <GateCard
        gate={approvalGate}
        sessionId="sess-42"
        canDecide
        onResolved={onResolved}
      />,
    );
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(screen.getByText("Approved")).toBeInTheDocument();
    expect(onResolved).toHaveBeenCalled();
  });

  it("treats a 409 approval_stale gracefully as 'Already resolved'", async () => {
    mockedPost.mockRejectedValue(
      new ApiError({
        status: 409,
        title: "stale",
        extensions: { code: "approval_stale" },
      }),
    );
    render(
      <GateCard
        gate={approvalGate}
        sessionId="sess-42"
        canDecide
        onResolved={() => undefined}
      />,
    );
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(screen.getByText("Already resolved")).toBeInTheDocument();
  });

  it("explains honestly instead of showing dead buttons without decide permission", () => {
    render(
      <GateCard
        gate={approvalGate}
        sessionId="sess-42"
        canDecide={false}
        onResolved={() => undefined}
      />,
    );
    expect(screen.queryByTestId("approve-button")).toBeNull();
    expect(screen.getByText(/need full access/i)).toBeInTheDocument();
  });
});

describe("GateCard question flow", () => {
  it("renders 'Question from agent' (never the raw ask_user) with a labeled textarea and submits", async () => {
    mockedPost.mockResolvedValue({});
    render(
      <GateCard
        gate={askGate}
        sessionId="sess-42"
        canDecide
        onResolved={() => undefined}
      />,
    );
    expect(screen.getByText("Question from agent")).toBeInTheDocument();
    expect(screen.queryByText("ask_user")).toBeNull();
    const textarea = screen.getByLabelText("Your answer");
    expect(textarea).toBeInTheDocument();
    await userEvent.type(textarea, "staging");
    await userEvent.click(screen.getByText("Send answer"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(mockedPost).toHaveBeenCalledWith(
      "/sessions/sess-42/ask_user/respond",
      expect.objectContaining({
        tool_call_id: "tc-2",
        response: "staging",
        gate_id: "g-2",
      }),
    );
  });

  it("submits a choice-only answer with an EMPTY free-text field", async () => {
    mockedPost.mockResolvedValue({});
    render(
      <GateCard
        gate={choicesGate}
        sessionId="sess-42"
        canDecide
        onResolved={() => undefined}
      />,
    );
    // Pick a choice WITHOUT typing anything.
    await userEvent.click(screen.getByRole("button", { name: "staging" }));
    const textarea = screen.getByLabelText("Your answer");
    expect(textarea).toHaveValue("");
    // The Send answer button is enabled for a choice-only answer (the Button
    // primitive marks unavailable actions with aria-disabled).
    const send = screen.getByText("Send answer");
    expect(send.closest("button")).not.toHaveAttribute("aria-disabled");
    await userEvent.click(send);
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(mockedPost).toHaveBeenCalledWith(
      "/sessions/sess-42/ask_user/respond",
      expect.objectContaining({
        tool_call_id: "tc-3",
        response: { choices: ["staging"], other: null },
        gate_id: "g-3",
      }),
    );
  });

  it("blocks Send answer only when there is neither a choice nor text", () => {
    render(
      <GateCard
        gate={choicesGate}
        sessionId="sess-42"
        canDecide
        onResolved={() => undefined}
      />,
    );
    expect(screen.getByText("Send answer").closest("button")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });
});
