import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { GateCard, type GateInfo } from "./GateCard";
import { ApiError, apiGet, apiPost } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiPost: vi.fn(),
    apiGet: vi.fn(),
  };
});

const mockedPost = vi.mocked(apiPost);
const mockedGet = vi.mocked(apiGet);

// The browser answer: no browser running unless a test says otherwise.
let browserRunning = false;

// GateCard's browser button reads the address and the browser state, so the
// card needs a router and a query client around it.
function renderGate(
  gate: GateInfo,
  props: Partial<Parameters<typeof GateCard>[0]> = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <GateCard
          gate={gate}
          sessionId="sess-42"
          canDecide
          onResolved={() => undefined}
          {...props}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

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

// The server sends each choice as an object {label, description?} (the label
// is what goes back in the answer), never a bare string.
const choicesGate: GateInfo = {
  kind: "ask",
  tool_call_id: "tc-3",
  gate_id: "g-3",
  prompt: "Pick an environment",
  choices: [
    { label: "staging", description: "the test bed" },
    { label: "production" },
  ],
};

// A choices question that takes ONE answer and no write-your-own text.
const singleNoOtherGate: GateInfo = {
  kind: "ask",
  tool_call_id: "tc-4",
  gate_id: "g-4",
  prompt: "Pick one",
  choices: [{ label: "yes" }, { label: "no" }],
  multiple: false,
  allow_other: false,
};

beforeEach(() => {
  mockedPost.mockReset();
  mockedGet.mockReset();
  browserRunning = false;
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/sessions/") && path.endsWith("/browser")) {
      return { running: browserRunning, may_control: true };
    }
    return {};
  });
});

describe("GateCard approval flow (the stuck-dialog fix)", () => {
  it("opens the feedback box on 'Reject with feedback'", async () => {
    renderGate(approvalGate);
    await userEvent.click(screen.getByTestId("reject-feedback-toggle"));
    expect(screen.getByLabelText("Reason for rejecting")).toBeInTheDocument();
  });

  it("clicking Approve while reject-feedback is open cancels feedback mode and approves (never stuck)", async () => {
    mockedPost.mockResolvedValue({});
    renderGate(approvalGate);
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
    renderGate(approvalGate, { onResolved });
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
    renderGate(approvalGate);
    await userEvent.click(screen.getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );
    expect(screen.getByText("Already resolved")).toBeInTheDocument();
  });

  it("a failed rejection from the reason box stays in it with the typed reason", async () => {
    mockedPost.mockRejectedValue(new Error("boom"));
    renderGate(approvalGate);
    await userEvent.click(screen.getByTestId("reject-feedback-toggle"));
    await userEvent.type(
      screen.getByLabelText("Reason for rejecting"),
      "too risky",
    );
    await userEvent.click(screen.getByRole("button", { name: /^reject$/i }));
    // The send failed: the card stays in the reason box with the reason kept,
    // so a plain Reject retry would send the reason, not an empty one.
    await waitFor(() =>
      expect(screen.getByLabelText("Reason for rejecting")).toBeInTheDocument(),
    );
    expect(screen.getByLabelText("Reason for rejecting")).toHaveValue(
      "too risky",
    );
  });

  it("explains honestly instead of showing dead buttons without decide permission", () => {
    renderGate(approvalGate, { canDecide: false });
    expect(screen.queryByTestId("approve-button")).toBeNull();
    expect(screen.getByText(/need full access/i)).toBeInTheDocument();
  });

  it("shows the browser button on a question", async () => {
    browserRunning = true;
    renderGate(askGate);
    await waitFor(() =>
      expect(screen.getByTestId("open-browser")).toBeInTheDocument(),
    );
  });

  it("does not look for a browser on an approval gate", () => {
    browserRunning = true;
    renderGate(approvalGate);
    expect(screen.getByTestId("approve-button")).toBeInTheDocument();
    expect(mockedGet).not.toHaveBeenCalled();
  });
});

describe("GateCard question flow", () => {
  it("renders 'Question from agent' (never the raw ask_user) with a labeled textarea and submits", async () => {
    mockedPost.mockResolvedValue({});
    renderGate(askGate);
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
    renderGate(choicesGate);
    // Pick a choice WITHOUT typing anything.
    await userEvent.click(screen.getByRole("button", { name: /staging/ }));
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
    renderGate(choicesGate);
    expect(screen.getByText("Send answer").closest("button")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("shows each choice's label and its description as a muted line", () => {
    renderGate(choicesGate);
    // The label is what goes back; the description is a second line, not the
    // button's name.
    expect(screen.getByRole("button", { name: /staging/ })).toBeInTheDocument();
    expect(screen.getByText("the test bed")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /production/ }),
    ).toBeInTheDocument();
  });

  it("sends a single-answer question's labels, never a pick and text together", async () => {
    mockedPost.mockResolvedValue({});
    renderGate(singleNoOtherGate);
    // allow_other false: no write-your-own text box at all.
    expect(screen.queryByLabelText("Your answer")).toBeNull();
    // Picking one choice replaces the other (a single answer).
    await userEvent.click(screen.getByRole("button", { name: /^yes$/ }));
    await userEvent.click(screen.getByRole("button", { name: /^no$/ }));
    expect(screen.getByRole("button", { name: /^yes$/ })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByRole("button", { name: /^no$/ })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await userEvent.click(screen.getByText("Send answer"));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/sessions/sess-42/ask_user/respond",
        expect.objectContaining({
          tool_call_id: "tc-4",
          response: { choices: ["no"], other: null },
        }),
      ),
    );
  });

  it("a single answer with a text box sends the text alone, not a pick and text", async () => {
    mockedPost.mockResolvedValue({});
    // multiple false but allow_other true: both a pick and text are possible
    // UI-wise, yet the server takes ONE answer, so the text wins alone.
    const gate: GateInfo = {
      kind: "ask",
      tool_call_id: "tc-5",
      gate_id: "g-5",
      prompt: "Pick or type",
      choices: [{ label: "yes" }],
      multiple: false,
      allow_other: true,
    };
    renderGate(gate);
    await userEvent.click(screen.getByRole("button", { name: /^yes$/ }));
    await userEvent.type(screen.getByLabelText("Your answer"), "my own text");
    // Typing cleared the pick (one answer only).
    expect(screen.getByRole("button", { name: /^yes$/ })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    // And picking clears the text.
    await userEvent.click(screen.getByRole("button", { name: /^yes$/ }));
    expect(screen.getByLabelText("Your answer")).toHaveValue("");
    await userEvent.type(screen.getByLabelText("Your answer"), "my own text");
    await userEvent.click(screen.getByText("Send answer"));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/sessions/sess-42/ask_user/respond",
        expect.objectContaining({
          tool_call_id: "tc-5",
          response: { choices: [], other: "my own text" },
        }),
      ),
    );
  });

  it("a multiple question keeps every pick and can add text", async () => {
    mockedPost.mockResolvedValue({});
    const gate: GateInfo = {
      kind: "ask",
      tool_call_id: "tc-6",
      gate_id: "g-6",
      prompt: "Pick any",
      choices: [{ label: "a" }, { label: "b" }],
      multiple: true,
      allow_other: true,
    };
    renderGate(gate);
    await userEvent.click(screen.getByRole("button", { name: /^a$/ }));
    await userEvent.click(screen.getByRole("button", { name: /^b$/ }));
    expect(screen.getByRole("button", { name: /^a$/ })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("button", { name: /^b$/ })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await userEvent.type(screen.getByLabelText("Your answer"), "and more");
    await userEvent.click(screen.getByText("Send answer"));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/sessions/sess-42/ask_user/respond",
        expect.objectContaining({
          tool_call_id: "tc-6",
          response: { choices: ["a", "b"], other: "and more" },
        }),
      ),
    );
  });
});
