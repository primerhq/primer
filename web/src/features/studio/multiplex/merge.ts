import type { TranscriptItem } from "../session/session-store";
import type { Lane } from "./lanes";

// What one session brings to the merged list.
export interface LaneItems {
  lane: Lane;
  items: readonly TranscriptItem[];
  /** The time of its oldest loaded record while older ones exist, else null. */
  loadedFrom: string | null;
}

export type MergedRow =
  | { kind: "item"; key: string; lane: Lane; item: TranscriptItem }
  /** Tool calls, thoughts and steps of a child, drawn as one line that opens. */
  | { kind: "work"; key: string; lane: Lane; items: TranscriptItem[] };

export interface Merged {
  rows: MergedRow[];
  /** The session whose older records must be read to show anything older. */
  limiting: string | null;
}

function timeOf(item: TranscriptItem): number {
  if (item.kind === "tool") return Date.parse(item.item.startedAt);
  return item.kind === "legacy" ? Number.NaN : Date.parse(item.createdAt);
}

function keyOf(lane: Lane, item: TranscriptItem, index: number): string {
  if (item.kind === "tool") return `${lane.sid}:tool:${item.item.seq}`;
  return item.kind === "legacy"
    ? `${lane.sid}:legacy:${index}`
    : `${lane.sid}:${item.kind}:${item.seq}`;
}

// What a child does between two messages. Its turn's end and its errors are
// not that: they stand on their own.
const STEPS: ReadonlySet<string> = new Set([
  "yield",
  "resume",
  "invocation",
  "binding",
  "graph_transition",
]);

const isWork = (lane: Lane, item: TranscriptItem): boolean =>
  lane.depth > 0 &&
  (item.kind === "tool" ||
    item.kind === "thought" ||
    (item.kind === "lifecycle" && STEPS.has(item.divider)));

// The rows of all sessions, oldest first. A session's own order always holds:
// a row counts as no earlier than the one before it in its session. Rows from
// before the point where every session is loaded are held back, so that
// loading more never adds a row between two that were read already.
export function mergeRows(sources: readonly LaneItems[]): Merged {
  let floor = Number.NEGATIVE_INFINITY;
  let limiting: string | null = null;
  for (const { lane, loadedFrom } of sources) {
    const from = loadedFrom === null ? Number.NaN : Date.parse(loadedFrom);
    if (from > floor || (limiting === null && loadedFrom !== null)) {
      limiting = lane.sid;
      if (from > floor) floor = from;
    }
  }

  const timed = sources.flatMap(({ lane, items }) => {
    let at = Number.NEGATIVE_INFINITY;
    return items.map((item, index) => {
      const own = timeOf(item);
      if (own > at) at = own;
      return { at, lane, item, key: keyOf(lane, item, index) };
    });
  });
  // The sort is stable, so equal times keep the order of the sessions and,
  // inside one, its own order.
  const shown = timed
    .filter((row) => row.at >= floor)
    .sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : 0));

  const rows: MergedRow[] = [];
  // The open work line of each child. A line takes more calls until a message
  // comes, so children that work side by side give one line each.
  let working = new Map<string, TranscriptItem[]>();
  for (const { lane, item, key } of shown) {
    if (!isWork(lane, item)) {
      working = new Map();
      rows.push({ kind: "item", key, lane, item });
      continue;
    }
    const line = working.get(lane.sid);
    if (line) {
      line.push(item);
      continue;
    }
    const items = [item];
    working.set(lane.sid, items);
    rows.push({ kind: "work", key: `work:${key}`, lane, items });
  }
  return { rows, limiting };
}

// "Ran 4 tools", or what the line holds when it ran none.
export function workText(items: readonly TranscriptItem[]): string {
  const tools = items.filter((item) => item.kind === "tool");
  if (tools.length === 0) {
    const step = items.find((item) => item.kind === "lifecycle");
    return step?.kind === "lifecycle" ? step.title : "Thought";
  }
  const failed = tools.filter(
    (t) => t.kind === "tool" && t.item.isError,
  ).length;
  const ran = `Ran ${tools.length} ${tools.length === 1 ? "tool" : "tools"}`;
  return failed > 0 ? `${ran}, ${failed} failed` : ran;
}
