import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { usePreferences } from "@/stores/preferences";
import { treeRow } from "@/test/session-tree";
import { SessionTree } from "./SessionTree";

const ROWS = [
  treeRow("alpha"),
  treeRow("bravo", { parent_session_id: "alpha" }),
  treeRow("charlie", { parent_session_id: "bravo" }),
  treeRow("delta"),
];

beforeEach(() => usePreferences.setState({ openedSessionIds: {} }));

const item = (name: string) =>
  screen.getByRole("treeitem", { name: new RegExp(name) });

it("is a tree the keyboard walks, opens and closes", async () => {
  const onOpen = vi.fn();
  render(
    <SessionTree
      items={ROWS}
      homeWorkspaceId="ws-alpha"
      label="Sessions"
      onOpen={onOpen}
    />,
  );
  const keys = async (keys: string) => userEvent.keyboard(keys);

  expect(item("alpha")).toHaveAttribute("aria-level", "1");
  expect(item("bravo")).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("treeitem", { name: /charlie/ })).toBeNull();

  item("alpha").focus();
  await keys("{ArrowDown}");
  expect(item("bravo")).toHaveFocus();
  await keys("{ArrowRight}");
  expect(item("charlie")).toHaveAttribute("aria-level", "3");
  await keys("{ArrowRight}");
  expect(item("charlie")).toHaveFocus();
  await keys("{ArrowLeft}");
  expect(item("bravo")).toHaveFocus();
  await keys("{ArrowLeft}");
  expect(screen.queryByRole("treeitem", { name: /charlie/ })).toBeNull();
  await keys("{End}");
  expect(item("delta")).toHaveFocus();
  await keys("{Home}");
  expect(item("alpha")).toHaveFocus();
  await keys("{Enter}");
  expect(onOpen).toHaveBeenCalledWith(ROWS[0]);
});

it("opens with the arrow without opening the session", async () => {
  const onOpen = vi.fn();
  render(
    <SessionTree
      items={ROWS}
      homeWorkspaceId="ws-alpha"
      label="Sessions"
      onOpen={onOpen}
    />,
  );
  const toggle = item("bravo").querySelector('[data-testid="tree-toggle"]');
  await userEvent.click(toggle as Element);
  expect(item("charlie")).toBeInTheDocument();
  expect(onOpen).not.toHaveBeenCalled();
});
