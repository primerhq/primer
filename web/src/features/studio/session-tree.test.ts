import { describe, expect, it } from "vitest";
import { treeRow } from "@/test/session-tree";
import {
  countsText,
  olderText,
  type TreeLine,
  visibleRows,
} from "./session-tree";

// Level, id and whether it is open (v) or closed (>).
const drawn = (lines: TreeLine[]) =>
  lines.map((l) => {
    if (l.kind === "more") return `${l.level}:${l.count} more`;
    if (l.kind === "link") return `${l.level}:-> ${l.id}`;
    const mark = l.hasChildren ? (l.open ? "v" : ">") : "";
    return `${l.level}:${l.id}${mark}`;
  });

const under = (id: string, parent: string) =>
  treeRow(id, { parent_session_id: parent });

// a > b > c > d, and e beside a.
const FOUR = [
  treeRow("a"),
  under("b", "a"),
  under("c", "b"),
  under("d", "c"),
  treeRow("e"),
];
const ALL = ["1:av", "2:bv", "3:cv", "4:d", "1:e"];

describe("visibleRows", () => {
  it.each<[string, Record<string, boolean>, string | null, string[]]>([
    ["only roots start open", {}, null, ["1:av", "2:b>", "1:e"]],
    ["the way to the open session is open", {}, "d", ALL],
    ["a person opens more", { b: true, c: true }, null, ALL],
    ["a person closes a root", { a: false }, null, ["1:a>", "1:e"]],
    [
      "closed in the middle",
      { b: true, c: false },
      null,
      ["1:av", "2:bv", "3:c>", "1:e"],
    ],
    ["closing cannot hide the open session", { a: false }, "d", ALL],
  ])("%s", (_, opened, current, expected) => {
    expect(drawn(visibleRows(FOUR, opened, current))).toEqual(expected);
  });

  it.each<
    [string, ReturnType<typeof treeRow>[], Record<string, number>, string[]]
  >([
    [
      "a parent that is not in the answer makes a root",
      [under("x", "gone"), under("y", "x")],
      {},
      ["1:xv", "2:y"],
    ],
    ["a loop ends", [under("p", "q"), under("q", "p")], {}, ["1:pv", "2:q"]],
    [
      "what is left out is the last line of its parent",
      [treeRow("a"), under("b", "a")],
      { a: 3 },
      ["1:av", "2:b", "2:3 more"],
    ],
    [
      "a parent whose children are all left out",
      [treeRow("a")],
      { a: 2 },
      ["1:av", "2:2 more"],
    ],
  ])("%s", (_, items, more, expected) => {
    expect(drawn(visibleRows(items, {}, null, more))).toEqual(expected);
  });

  it("counts each row among its siblings", () => {
    const lines = visibleRows(FOUR, {}, null);
    expect(
      lines.map((l) =>
        l.kind === "session" ? [l.id, l.posinset, l.setsize] : null,
      ),
    ).toEqual([
      ["a", 1, 2],
      ["b", 1, 1],
      ["e", 2, 2],
    ]);
  });

  it("a link is a closed last child and does not hold its parent open", () => {
    const items = [treeRow("a"), under("b", "a")];
    const links = {
      a: [
        {
          id: "link:x",
          workspaceId: "w",
          workspaceName: "W",
          rows: [treeRow("x")],
        },
      ],
    };
    const lines = visibleRows(items, {}, "x", {}, links);
    expect(lines.map((l) => l.kind)).toEqual(["session", "session", "link"]);
    const link = lines[2];
    expect(link?.kind === "link" ? link : null).toMatchObject({
      level: 2,
      posinset: 2,
      setsize: 2,
      parentId: "a",
    });
    const aLine = lines[0];
    expect(aLine?.kind === "session" ? aLine.pinned : null).toBe(false);
    expect(visibleRows(items, { a: false }, "x", {}, links)).toHaveLength(1);
  });
});

it("says the counts and what is left out in plain words", () => {
  expect(countsText({ total: 3, running: 1, needs_person: 1 })).toBe(
    "3 sessions, 1 working, 1 needs you",
  );
  expect(countsText({ total: 1, running: 0, needs_person: 0 })).toBe(
    "1 session",
  );
  expect(countsText({ total: 2, running: 0, needs_person: 2 }, "below")).toBe(
    "2 sessions below, 2 need you",
  );
  expect(olderText(1)).toBe("1 older session is not shown");
  expect(olderText(340)).toBe("340 older sessions are not shown");
});
