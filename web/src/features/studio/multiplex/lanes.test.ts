import { treeRow } from "@/test/session-tree";
import {
  drawnRows,
  giveColours,
  LANE_COLOURS,
  laneOf,
  MAX_LANES,
} from "./lanes";

test("a session keeps its colour when others start or go", () => {
  const first = giveColours(new Map(), [treeRow("a"), treeRow("b")]);
  expect([...first]).toEqual([
    ["a", 1],
    ["b", 2],
  ]);
  const later = giveColours(first, [treeRow("new"), treeRow("b")]);
  expect(later.get("b")).toBe(2);
  expect(later.get("new")).toBe(3);
  expect(giveColours(later, [treeRow("b")])).toBe(later);
});

test("the colours start again after the last one", () => {
  const rows = Array.from({ length: LANE_COLOURS + 1 }, (_, i) =>
    treeRow(`s${i}`),
  );
  expect(giveColours(new Map(), rows).get(`s${LANE_COLOURS}`)).toBe(1);
});

test.each([
  [{ needs_person: true, session_state: "running" as const }, "needs you"],
  [{ session_state: "running" as const }, "working"],
  [{ session_state: "parked" as const }, "waiting"],
  [{ session_state: "ended" as const, status: "ended" as const }, "done"],
])("a row %j reads %s", (over, state) => {
  expect(laneOf(treeRow("sess-0123456789ab", over), 1)).toMatchObject({
    state,
    shortId: "6789ab",
  });
});

test("only the sessions with the newest activity are drawn, in tree order", () => {
  const rows = Array.from({ length: MAX_LANES + 5 }, (_, i) =>
    treeRow(`s${i}`, {
      last_activity_at: new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString(),
    }),
  );
  const drawn = drawnRows(rows).map((row) => row.session_id);
  // One place is the top session's.
  expect(drawn).toHaveLength(MAX_LANES - 1);
  expect(drawn[0]).toBe("s6");
  expect(drawn.at(-1)).toBe(`s${MAX_LANES + 4}`);
});
