import type { SessionCounts, SessionTreeRow } from "@/api/types";
import type { TreeLink } from "./workspace-links";

export type TreeLine =
  | {
      kind: "session";
      id: string;
      row: SessionTreeRow;
      level: number;
      setsize: number;
      posinset: number;
      hasChildren: boolean;
      open: boolean;
      /** On the way to the session on the screen, so it cannot be closed. */
      pinned: boolean;
      parentId: string | null;
    }
  | {
      kind: "link";
      id: string;
      link: TreeLink;
      level: number;
      setsize: number;
      posinset: number;
      parentId: string;
    }
  | {
      kind: "more";
      id: string;
      count: number;
      level: number;
      parentId: string;
    };

// The rows to draw, parents before children, to any depth. A row whose parent
// is not in the answer is a root, and a loop of parents is cut where it closes.
// Only roots start open; the way down to `currentId` is always open.
export function visibleRows(
  items: readonly SessionTreeRow[],
  opened: Readonly<Record<string, boolean>>,
  currentId: string | null,
  more: Readonly<Record<string, number>> = {},
  links: Readonly<Record<string, readonly TreeLink[]>> = {},
): TreeLine[] {
  const byId = new Map(items.map((row) => [row.session_id, row]));
  const parentOf = (row: SessionTreeRow): string | null => {
    const parent = row.parent_session_id;
    return parent && parent !== row.session_id && byId.has(parent)
      ? parent
      : null;
  };

  const linked = new Map<string, SessionTreeRow[]>();
  for (const row of items) {
    const parent = parentOf(row);
    if (parent !== null) {
      linked.set(parent, [...(linked.get(parent) ?? []), row]);
    }
  }

  // A forest without loops: walk from the true roots, then from whatever a
  // loop kept out of reach.
  const kids = new Map<string, SessionTreeRow[]>();
  const reached = new Set<string>();
  const roots: SessionTreeRow[] = [];
  const reach = (top: SessionTreeRow): void => {
    roots.push(top);
    reached.add(top.session_id);
    const queue = [top];
    for (const row of queue) {
      const fresh = (linked.get(row.session_id) ?? []).filter(
        (child) => !reached.has(child.session_id),
      );
      for (const child of fresh) reached.add(child.session_id);
      kids.set(row.session_id, fresh);
      queue.push(...fresh);
    }
  };
  for (const row of items) if (parentOf(row) === null) reach(row);
  for (const row of items) if (!reached.has(row.session_id)) reach(row);

  const path = new Set<string>();
  let at = currentId === null ? undefined : byId.get(currentId);
  while (at) {
    const parent = parentOf(at);
    if (parent === null || path.has(parent)) break;
    path.add(parent);
    at = byId.get(parent);
  }

  const lines: TreeLine[] = [];
  type Pending =
    | {
        row: SessionTreeRow;
        level: number;
        pos: number;
        size: number;
        parentId: string | null;
      }
    | TreeLine;
  const stack: Pending[] = [];
  // Reversed, so that the first of them comes off the stack first.
  const push = (
    rows: SessionTreeRow[],
    level: number,
    parentId: string | null,
    extra = 0,
  ) => {
    const size = rows.length + extra;
    const next = rows.map((row, i) => ({
      row,
      level,
      pos: i + 1,
      size,
      parentId,
    }));
    stack.push(...next.reverse());
  };
  push(roots, 1, null);
  while (stack.length > 0) {
    const next = stack.pop() as Pending;
    if ("kind" in next) {
      lines.push(next);
      continue;
    }
    const { row, level, pos, size, parentId } = next;
    const id = row.session_id;
    const children = kids.get(id) ?? [];
    const left = more[id] ?? 0;
    const away = links[id] ?? [];
    const hasChildren = children.length > 0 || away.length > 0 || left > 0;
    const pinned = hasChildren && path.has(id);
    const open = hasChildren && (pinned || (opened[id] ?? level === 1));
    lines.push({
      kind: "session",
      id,
      row,
      level,
      setsize: size,
      posinset: pos,
      hasChildren,
      open,
      pinned,
      parentId,
    });
    if (!open) continue;
    // Pushed first, so that it comes out after every child.
    if (left > 0) {
      stack.push({
        kind: "more",
        id: `${id}:more`,
        count: left,
        level: level + 1,
        parentId: id,
      });
    }
    stack.push(
      ...away
        .map((link, i) => ({
          kind: "link" as const,
          id: link.id,
          link,
          level: level + 1,
          setsize: children.length + away.length,
          posinset: children.length + i + 1,
          parentId: id,
        }))
        .reverse(),
    );
    push(children, level + 1, id, away.length);
  }
  return lines;
}

const plural = (n: number, one: string, many: string): string =>
  `${n} ${n === 1 ? one : many}`;

// "3 sessions, 1 working, 1 needs you". `where` follows the first part.
export function countsText(counts: SessionCounts, where = ""): string {
  const head = plural(counts.total, "session", "sessions");
  return [
    where ? `${head} ${where}` : head,
    counts.running > 0 ? `${counts.running} working` : "",
    counts.needs_person > 0
      ? plural(counts.needs_person, "needs you", "need you")
      : "",
  ]
    .filter(Boolean)
    .join(", ");
}

export function olderText(count: number): string {
  return `${plural(count, "older session is", "older sessions are")} not shown`;
}
