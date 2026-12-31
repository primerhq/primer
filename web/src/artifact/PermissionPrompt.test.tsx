import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Need } from "@/artifact/calls";
import { PermissionPrompt } from "@/artifact/PermissionPrompt";

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

it("takes no yes from somebody in the middle of clicking", () => {
  const onAnswer = vi.fn();
  render(
    <PermissionPrompt
      title="Sales"
      author="ann"
      missing={[{ kind: "agent", id: "report" }]}
      onAnswer={onAnswer}
    />,
  );
  const allow = screen.getByRole("button", { name: "Allow" });
  const wait = (ms: number) => act(() => void vi.advanceTimersByTime(ms));

  for (let press = 0; press < 5; press++) {
    wait(400);
    if (press % 2) fireEvent.keyDown(document.body, { key: "a" });
    else fireEvent.pointerDown(document.body);
  }
  wait(499);
  expect(allow).toBeDisabled();
  wait(1);
  expect(allow).toBeEnabled();

  // From here on a press is the answer itself.
  fireEvent.pointerDown(allow);
  expect(allow).toBeEnabled();
  fireEvent.click(allow);
  expect(onAnswer.mock.calls).toEqual([[true]]);
});

it.each<[string, Need[], number]>([
  ["only reads", [{ kind: "collection", id: "notes", change: false }], 0],
  ["runs a tool", [{ kind: "tool", id: "misc__calculate" }], 1],
])("says who may read the runs of a page that %s", (_what, missing, times) => {
  render(
    <PermissionPrompt
      title="Sales"
      author={null}
      missing={missing}
      onAnswer={vi.fn()}
    />,
  );
  expect(screen.queryAllByText(/for everybody there to read/)).toHaveLength(
    times,
  );
});

it.each<[string, Need[], number]>([
  ["reads", [{ kind: "api", method: "GET", path: "/v1/agents" }], 0],
  ["changes", [{ kind: "collection", id: "notes", change: true }], 1],
  ["may do everything", [{ kind: "everything" }], 1],
])("says what lasts of a page that %s", (_what, missing, times) => {
  render(
    <PermissionPrompt
      title="Sales"
      author={null}
      missing={missing}
      onAnswer={vi.fn()}
    />,
  );
  expect(
    screen.queryAllByText(/also in what your agents do later/),
  ).toHaveLength(times);
});
