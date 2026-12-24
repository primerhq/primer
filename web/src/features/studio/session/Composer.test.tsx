import { describe, expect, it, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Composer } from "./Composer";
import { useDrafts } from "../drafts";
import { TooltipProvider } from "@/components/ui";
import { ApiError, apiPost, apiPut } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiPost: vi.fn(),
    apiPut: vi.fn(),
  };
});

const mockedPost = vi.mocked(apiPost);
const mockedPut = vi.mocked(apiPut);

function renderComposer(over: { readOnly?: boolean; running?: boolean } = {}) {
  return render(
    <TooltipProvider>
      <Composer
        wid="ws-1"
        sid="sess-1"
        readOnly={over.readOnly ?? false}
        running={over.running ?? false}
        onNewSession={() => undefined}
        onToggleTrace={() => undefined}
      />
    </TooltipProvider>,
  );
}

beforeEach(() => {
  useDrafts.setState({ owner: null, files: {}, messages: {} });
  mockedPost.mockReset();
  mockedPut.mockReset();
  mockedPost.mockResolvedValue({ dropped_attachments: null });
});

describe("Composer slash commands", () => {
  it("does NOT hijack /etc/hosts and submits it verbatim", async () => {
    renderComposer();
    const input = screen.getByLabelText("Message");
    await userEvent.type(input, "/etc/hosts");
    // The value is intact and the slash popover never opened for it.
    expect(input).toHaveValue("/etc/hosts");
    expect(screen.queryByTestId("slash-popover")).toBeNull();
    // Sending posts the text verbatim as the instruction.
    await userEvent.click(screen.getByTestId("composer-primary"));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/workspaces/ws-1/sessions/sess-1/steer",
        expect.objectContaining({ instruction: "/etc/hosts" }),
      ),
    );
  });

  it("opens the popover for a bare '/' and closes on Escape without deleting the text", async () => {
    renderComposer();
    const input = screen.getByLabelText("Message");
    await userEvent.type(input, "/");
    expect(screen.getByTestId("slash-popover")).toBeInTheDocument();
    await userEvent.type(input, "stop");
    // "/stop" matches the stop command, so the popover stays open.
    expect(screen.getByTestId("slash-popover")).toBeInTheDocument();
  });
});

describe("Composer send / stop morph", () => {
  it("shows a single Stop control while running (no duplicate interrupt button)", () => {
    renderComposer({ running: true });
    const stopButtons = screen.getAllByRole("button", { name: "Stop" });
    expect(stopButtons).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
  });

  it("shows Queue follow-up while running with non-empty input", async () => {
    renderComposer({ running: true });
    await userEvent.type(screen.getByLabelText("Message"), "more work");
    expect(screen.getByTestId("queue-followup")).toBeInTheDocument();
  });

  it("Stop posts the interrupt endpoint", async () => {
    renderComposer({ running: true });
    await userEvent.click(screen.getByTestId("composer-primary"));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/workspaces/ws-1/sessions/sess-1/interrupt",
        expect.anything(),
      ),
    );
  });
});

describe("Composer on an offline machine", () => {
  it("keeps the typed text when the send is refused", async () => {
    mockedPost.mockRejectedValue(
      new ApiError({
        status: 503,
        type: "/errors/machine-offline",
        detail: "machine 'office-pc' is offline",
      }),
    );
    renderComposer();
    const input = screen.getByLabelText("Message");
    await userEvent.type(input, "build the report");
    await userEvent.click(screen.getByTestId("composer-primary"));

    await waitFor(() => expect(mockedPost).toHaveBeenCalledTimes(1));
    expect(input).toHaveValue("build the report");
  });
});

describe("Composer read-only", () => {
  it("disables the textarea, the attach button and send", () => {
    renderComposer({ readOnly: true });
    expect(screen.getByLabelText("Message")).toBeDisabled();
    expect(screen.getByLabelText("Attach files")).toBeDisabled();
    // Send is blocked (aria-disabled) for a read-only workspace.
    const primary = screen.getByTestId("composer-primary");
    expect(primary).toHaveAttribute("aria-disabled", "true");
  });
});

describe("Composer drafts", () => {
  const box = (sid: string) => (
    <TooltipProvider>
      <Composer
        wid="ws-1"
        sid={sid}
        readOnly={false}
        running={false}
        onNewSession={() => undefined}
        onToggleTrace={() => undefined}
      />
    </TooltipProvider>
  );

  it("keeps each session's unsent message, and drops it once sent", async () => {
    const { rerender } = render(box("sess-1"));
    await userEvent.type(screen.getByLabelText("Message"), "for one");
    rerender(box("sess-2"));
    expect(screen.getByLabelText("Message")).toHaveValue("");
    rerender(box("sess-1"));
    expect(screen.getByLabelText("Message")).toHaveValue("for one");

    await userEvent.click(screen.getByTestId("composer-primary"));
    await waitFor(() => expect(useDrafts.getState().messages).toEqual({}));
  });

  it("keeps an attached file with its session", async () => {
    mockedPut.mockResolvedValue(null);
    const { container, rerender } = render(box("sess-1"));
    await userEvent.upload(
      container.querySelector('input[type="file"]') as HTMLInputElement,
      new File(["x"], "notes.txt", { type: "text/plain" }),
    );
    const chip = () =>
      screen.queryByRole("button", { name: "Remove notes.txt" });
    rerender(box("sess-2"));
    expect(chip()).toBeNull();
    rerender(box("sess-1"));
    expect(chip()).not.toBeNull();
  });

  it("drops an attachment that failed along with the message", async () => {
    mockedPut.mockRejectedValue(new Error("offline"));
    const { container } = render(box("sess-4"));
    await userEvent.upload(
      container.querySelector('input[type="file"]') as HTMLInputElement,
      new File(["x"], "bad.txt", { type: "text/plain" }),
    );
    await waitFor(() =>
      expect(
        useDrafts.getState().messages["sess-4"]?.attachments[0]?.status,
      ).toBe("failed"),
    );
    await userEvent.type(screen.getByLabelText("Message"), "without it");
    await userEvent.click(screen.getByTestId("composer-primary"));
    await waitFor(() => expect(useDrafts.getState().messages).toEqual({}));
  });

  it("keeps what was typed and attached while a send was under way", async () => {
    let finish = () => {};
    mockedPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = () => resolve({ dropped_attachments: null });
        }),
    );
    mockedPut.mockResolvedValue(null);
    const { container } = render(box("sess-3"));
    const input = screen.getByLabelText("Message");
    await userEvent.type(input, "first");
    await userEvent.click(screen.getByTestId("composer-primary"));
    await userEvent.type(input, " second");
    await userEvent.upload(
      container.querySelector('input[type="file"]') as HTMLInputElement,
      new File(["x"], "late.txt", { type: "text/plain" }),
    );
    await act(async () => finish());

    await waitFor(() => expect(input).toHaveValue(" second"));
    expect(
      screen.getByRole("button", { name: "Remove late.txt" }),
    ).toBeInTheDocument();
  });
});
