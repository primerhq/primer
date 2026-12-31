import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { type Approval, ApprovalPopup } from "@/artifact/ApprovalPopup";

/** Renders the popup and returns the `onAnswer` mock. */
function show(more: Partial<Approval> = {}, onStop?: () => void) {
  const onAnswer = vi.fn();
  render(
    <ApprovalPopup
      title="Sales"
      approval={{
        tool: "system__create_agent",
        arguments: '{\n  "id": "a",\n  "note": "x\u202e\ufe0f\u3164y"\n}',
        reason: null,
        others: null,
        ...more,
      }}
      onAnswer={onAnswer}
      onStop={onStop}
    />,
  );
  return onAnswer;
}

/** Advances past the half second the popup waits for. */
function settle() {
  act(() => void vi.advanceTimersByTime(500));
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

it("shows the page, the tool and every argument as it is", () => {
  show();
  expect(
    screen.getByRole("dialog", { name: "Allow this call?" }),
  ).toHaveTextContent("Sales");
  expect(
    screen.getByRole("dialog", { name: "Allow this call?" }),
  ).toHaveTextContent("system__create_agent");
  expect(screen.getByLabelText("Arguments").textContent).toBe(
    '{\n  "id": "a",\n  "note": "x\\u{202e}\\u{fe0f}\\u{3164}y"\n}',
  );
  expect(screen.queryByText(/Scroll to see/)).not.toBeInTheDocument();
});

it("says where it works, and that there is more than fits", () => {
  show({ workspace: "Home", arguments: "x".repeat(12_345) });
  const dialog = screen.getByRole("dialog", { name: "Allow this call?" });
  expect(dialog).toHaveTextContent("In the workspace Home");
  expect(dialog).toHaveTextContent("These are 12,345 characters.");
});

it("offers a way out only when it is given one", () => {
  const stop = { name: "Reject all and stop this page" };
  show();
  expect(screen.queryByRole("button", stop)).not.toBeInTheDocument();
  cleanup();

  const onStop = vi.fn();
  const onAnswer = show({}, onStop);
  expect(screen.getByRole("button", stop)).toBeDisabled();
  settle();
  fireEvent.click(screen.getByRole("button", stop));
  expect(onStop).toHaveBeenCalledTimes(1);
  expect(onAnswer).not.toHaveBeenCalled();
});

it("says why it asks, and that an answer got lost", () => {
  show({ reason: "It \u200bwrites", again: true });
  const dialog = screen.getByRole("dialog", { name: "Allow this call?" });
  expect(dialog).toHaveTextContent("Why you are asked: It \\u{200b}writes");
  expect(dialog).toHaveTextContent("primer did not get your answer");
});

it.each(["Approve", "Reject", "Close", "Escape"])(
  "takes no %s from somebody in the middle of clicking",
  (name) => {
    const onAnswer = show();
    // Pressing Escape and pressing a button are the two ways a call is answered.
    function press() {
      if (name === "Escape")
        fireEvent.keyDown(document.body, { key: "Escape" });
      else fireEvent.click(screen.getByRole("button", { name }));
    }
    // Before the wait is over a press is somebody in the middle of clicking.
    press();
    expect(onAnswer).not.toHaveBeenCalled();
    // From here on a press is the answer itself.
    settle();
    press();
    expect(onAnswer.mock.calls).toEqual([[name === "Approve"]]);
  },
);

it.each<[Approval["others"], string]>([
  [{ users: ["ann"] }, "once ann or an admin approves"],
  [
    { users: ["ann", "bob"], roles: ["user"] },
    "once ann, bob, anybody with the role user or an admin approves",
  ],
  [{ roles: ["admin"] }, "once an admin approves"],
])("names who decides instead", (others, words) => {
  const onStop = vi.fn();
  const onAnswer = show({ others }, onStop);
  const dialog = screen.getByRole("dialog", {
    name: "This waits for somebody else",
  });
  expect(dialog).toHaveTextContent(words);
  expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  // A wait for somebody else needs no calm hands, so Hide answers at once.
  fireEvent.click(screen.getByRole("button", { name: "Hide" }));
  expect(onAnswer.mock.calls).toEqual([[false]]);
  settle();
  fireEvent.click(screen.getByRole("button", { name: "Stop this page" }));
  expect(onStop).toHaveBeenCalledTimes(1);
});
