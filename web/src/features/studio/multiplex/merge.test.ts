import type { TranscriptItem } from "../session/session-store";
import type { Lane } from "./lanes";
import { mergeRows, workText, type LaneItems } from "./merge";

const lane = (sid: string, depth = 1): Lane => ({
  sid,
  wid: "w",
  name: sid,
  shortId: sid,
  depth,
  tone: depth === 0 ? null : 1,
  state: "waiting",
});

const at = (minute: number): string =>
  new Date(Date.UTC(2026, 0, 1, 10, minute)).toISOString();

const said = (seq: number, minute: number): TranscriptItem => ({
  kind: "assistant",
  seq,
  text: `m${seq}`,
  createdAt: at(minute),
  turnNo: 0,
});

const tool = (
  seq: number,
  minute: number,
  isError = false,
): TranscriptItem => ({
  kind: "tool",
  item: {
    id: `t${seq}`,
    name: "read",
    args: null,
    result: null,
    isError,
    status: "done",
    startedAt: at(minute),
    completedAt: at(minute),
    seq,
  },
});

const from = (
  one: Lane,
  items: TranscriptItem[],
  loadedFrom: string | null = null,
): LaneItems => ({ lane: one, items, loadedFrom });

const keys = (sources: LaneItems[]) =>
  mergeRows(sources).rows.map((row) => row.key);

test("rows of all sessions stand in the order of their times", () => {
  expect(
    keys([
      from(lane("top", 0), [said(1, 1), said(2, 5)]),
      from(lane("x"), [said(1, 3), said(2, 7)]),
    ]),
  ).toEqual([
    "top:assistant:1",
    "x:assistant:1",
    "top:assistant:2",
    "x:assistant:2",
  ]);
});

test("a session's own order holds against its times", () => {
  // A clock that went back, and a row without a time.
  expect(
    keys([
      from(lane("x"), [
        said(1, 5),
        said(2, 2),
        { kind: "legacy", role: "user", text: "hi" },
      ]),
      from(lane("y"), [said(1, 4), said(2, 6)]),
    ]),
  ).toEqual([
    "y:assistant:1",
    "x:assistant:1",
    "x:assistant:2",
    "x:legacy:2",
    "y:assistant:2",
  ]);
});

test("rows from before every session is loaded are held back", () => {
  const merged = mergeRows([
    from(lane("top", 0), [said(1, 1), said(2, 9)]),
    from(lane("x"), [said(50, 6)], at(6)),
    from(lane("y"), [said(80, 3)], at(3)),
  ]);
  expect(merged.rows.map((row) => row.key)).toEqual([
    "x:assistant:50",
    "top:assistant:2",
  ]);
  expect(merged.limiting).toBe("x");
});

test("children that work side by side give one line each until a message", () => {
  const { rows } = mergeRows([
    from(lane("x"), [tool(1, 1), tool(2, 3), said(3, 5), tool(4, 6)]),
    from(lane("y"), [tool(1, 2), tool(2, 4, true)]),
  ]);
  expect(
    rows.map((row) =>
      row.kind === "work"
        ? `${row.lane.sid}: ${workText(row.items)}`
        : `${row.lane.sid} said`,
    ),
  ).toEqual([
    "x: Ran 2 tools",
    "y: Ran 2 tools, 1 failed",
    "x said",
    "x: Ran 1 tool",
  ]);
});

test("the top session's tools are drawn one by one", () => {
  const { rows } = mergeRows([from(lane("top", 0), [tool(1, 1), tool(2, 2)])]);
  expect(rows.map((row) => row.kind)).toEqual(["item", "item"]);
});
