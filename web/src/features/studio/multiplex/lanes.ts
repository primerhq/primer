import type { SessionTreeRow } from "@/api/types";

export type LaneState = "working" | "needs you" | "waiting" | "done";

// One session of a Multiplexed Chat: what its rows are marked with.
export interface Lane {
  sid: string;
  wid: string;
  name: string;
  /** The end of the id: the start is the same for every session. */
  shortId: string;
  depth: number;
  /** 1 to 6, or null for the session at the top, which stays grey. */
  tone: number | null;
  state: LaneState;
}

export const LANE_COLOURS = 6;
/** The view holds the newest this many sessions; each one is read in full pages. */
export const MAX_LANES = 50;

const SHORT_ID = 6;
export const shortId = (sid: string): string => sid.slice(-SHORT_ID);

type StateSource = Pick<
  SessionTreeRow,
  "status" | "session_state" | "needs_person"
>;

export function laneState(row: StateSource): LaneState {
  if (row.needs_person) return "needs you";
  if (row.session_state === "running") return "working";
  return row.status === "ended" ? "done" : "waiting";
}

// The sessions below the top one that are drawn, in the order of the tree.
export function drawnRows(rows: readonly SessionTreeRow[]): SessionTreeRow[] {
  if (rows.length < MAX_LANES) return [...rows];
  const newest = [...rows]
    .sort((a, b) => b.last_activity_at.localeCompare(a.last_activity_at))
    .slice(0, MAX_LANES - 1);
  const kept = new Set(newest.map((row) => row.session_id));
  return rows.filter((row) => kept.has(row.session_id));
}

// A session keeps the colour it was first given, whatever starts or goes after
// it. Returns `given` itself when nobody is new.
export function giveColours(
  given: ReadonlyMap<string, number>,
  rows: readonly SessionTreeRow[],
): ReadonlyMap<string, number> {
  const fresh = rows.filter((row) => !given.has(row.session_id));
  if (fresh.length === 0) return given;
  const next = new Map(given);
  for (const row of fresh) {
    next.set(row.session_id, (next.size % LANE_COLOURS) + 1);
  }
  return next;
}

export function laneOf(row: SessionTreeRow, tone: number | null): Lane {
  return {
    sid: row.session_id,
    wid: row.workspace_id,
    name: row.name || row.session_id,
    shortId: shortId(row.session_id),
    depth: row.depth,
    tone,
    state: laneState(row),
  };
}
