// The one format of a .todo file: "- [mark] T-<n> (detail) text | part | part",
// one item per line. The reader is tolerant: any label or none will do, and a
// line that looks like an item and is not one is kept as a stray, so a
// hand-edited list never loses it on screen.

export type TodoState = "open" | "in_progress" | "blocked" | "done" | "dropped";

export interface TodoItem {
  kind: "item";
  line: number;
  state: TodoState;
  id: string | null;
  detail: string | null;
  text: string;
  high: boolean;
  due: string | null;
  from: string | null;
  see: string[];
}

export interface TodoStray {
  kind: "stray";
  line: number;
  text: string;
}

export interface TodoList {
  title: string | null;
  rows: Array<TodoItem | TodoStray>;
}

const STATES: Record<string, TodoState> = {
  " ": "open",
  "~": "in_progress",
  "!": "blocked",
  x: "done",
  X: "done",
  "-": "dropped",
};

// Agents number their steps in their own way too, as in "B2-1".
const ITEM =
  /^\s*(?:[-*+]|\d+[.)]) \[([ ~!xX-])\] (?:([A-Za-z]\w*-\d+) )?(.+)$/;
// A small box or an item number at the start, with any list sign or none. "[ab](url)" is a link.
const LOOKS_LIKE_ITEM =
  /^\s*(?:(?:[-*+]|\d+[.)])\s*)?(?:\[[^\]]{0,3}\](?!\()|T-\d+)/;
const DUE = /^due (\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))$/;

// The round brackets may hold brackets of their own, as a proof often does.
function takeDetail(rest: string): { detail: string | null; body: string } {
  let depth = 0;
  for (let i = 0; rest.startsWith("(") && i < rest.length; i += 1) {
    if (rest[i] === "(") depth += 1;
    if (rest[i] === ")") depth -= 1;
    if (depth === 0) {
      if (rest[i + 1] !== " ") break;
      return { detail: rest.slice(1, i), body: rest.slice(i + 2) };
    }
  }
  return { detail: null, body: rest };
}

function readItem(line: string, no: number): TodoItem | null {
  const match = ITEM.exec(line);
  if (match == null) return null;
  const [, mark = "", id = null, rest = ""] = match;
  const state = STATES[mark] ?? "open";
  // An open item has no round brackets of its own: they belong to its text.
  const { detail, body } =
    state === "open" ? { detail: null, body: rest } : takeDetail(rest);
  const [first = "", ...parts] = body.split(" | ");
  const item: TodoItem = {
    kind: "item",
    line: no,
    state,
    id,
    detail,
    text: first,
    high: false,
    due: null,
    from: null,
    see: [],
  };
  for (const part of parts) {
    const word = part.trim();
    const due = DUE.exec(word);
    if (word === "high") item.high = true;
    else if (due != null) item.due = due[1] ?? null;
    else if (word.startsWith("from ")) item.from = word.slice(5);
    else if (word.startsWith("see ")) item.see.push(word.slice(4));
    else item.text += ` | ${part}`;
  }
  item.text = item.text.trim();
  return item;
}

export function parseTodo(source: string): TodoList {
  const lines = source.split(/\r?\n/);
  const head = lines[0] ?? "";
  const title = head.startsWith("# ") ? head.slice(2).trim() : null;
  const rows: TodoList["rows"] = [];
  lines.forEach((raw, index) => {
    const line = raw.trimEnd();
    const item = readItem(line, index + 1);
    if (item != null) rows.push(item);
    else if (LOOKS_LIKE_ITEM.test(line)) {
      rows.push({ kind: "stray", line: index + 1, text: line });
    }
  });
  return { title, rows };
}

export function isTodoPath(path: string): boolean {
  return path.toLowerCase().endsWith(".todo");
}

export function isFinished(state: TodoState): boolean {
  return state === "done" || state === "dropped";
}
