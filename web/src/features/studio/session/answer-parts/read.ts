// Reads the parts an answer may hold: JSX tags with a fixed set of names. It
// only reads. Nothing in an answer runs: a value is a literal, and whatever is
// not one stays the text it was written as.

export const BLOCK_PARTS = [
  "Callout",
  "Card",
  "Chart",
  "Columns",
  "Connect",
  "Details",
  "Progress",
  "Stat",
  "Step",
  "Steps",
  "Tab",
  "Table",
  "Tabs",
] as const;
export const INLINE_PARTS = ["Badge", "Reply"] as const;

export type BlockPart = (typeof BLOCK_PARTS)[number];
export type InlinePart = (typeof INLINE_PARTS)[number];
export type PartName = BlockPart | InlinePart;

export type Value =
  string | number | boolean | null | Value[] | { [key: string]: Value };

export interface Part {
  name: PartName;
  props: ReadonlyMap<string, Value>;
  /** What stands between the tags, "" for a tag that closes itself. */
  inner: string;
  /** Where the tag starts, and where the text after the part does. */
  start: number;
  end: number;
  /** False when the closing tag is not there: `inner` goes to the end. */
  closed: boolean;
}

const NAMES = new Set<string>([...BLOCK_PARTS, ...INLINE_PARTS]);
const isPartName = (name: string): name is PartName => NAMES.has(name);

const NAME_AT = /<([A-Z][A-Za-z]*)(?=[\s/>]|$)/y;
const PROP_AT = /[A-Za-z_][\w-]*/y;
const SPACE_AT = /\s*/y;
const NUMBER_AT = /-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/y;
const WORD_AT = /true|false|null|undefined/y;
// A fence may open on the line that starts its list item.
const FENCE_AT = /[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*(`{3,}|~{3,})/y;
const TICKS_AT = /`+/y;
const CLOSE_AT = /<\/([A-Z][A-Za-z]*)\s*>/y;

// Lists and objects of an answer nest this deep at most: it is untrusted text.
const MAX_NESTING = 20;

function match(re: RegExp, text: string, at: number): RegExpExecArray | null {
  re.lastIndex = at;
  return re.exec(text);
}

const skipSpace = (text: string, at: number): number =>
  at + (match(SPACE_AT, text, at)?.[0].length ?? 0);

// The text ended before the thing did: more of it may still be coming.
class Unfinished extends Error {}
// It is there and it is not a literal.
class NotLiteral extends Error {}

interface Read<T> {
  value: T;
  end: number;
}

const ESCAPES: Record<string, string> = { n: "\n", t: "\t", r: "\r" };

function readString(text: string, at: number): Read<string> {
  const quote = text[at];
  let value = "";
  for (let i = at + 1; i < text.length; i += 1) {
    const ch = text[i] as string;
    if (ch === quote) return { value, end: i + 1 };
    if (ch === "\\") {
      const next = text[i + 1];
      if (next === undefined) break;
      const code = /^u([\da-fA-F]{4})/.exec(text.slice(i + 1, i + 6))?.[1];
      if (code === undefined) {
        value += ESCAPES[next] ?? next;
        i += 1;
      } else {
        value += String.fromCharCode(Number.parseInt(code, 16));
        i += 5;
      }
    } else if (quote === "`" && ch === "$" && text[i + 1] === "{") {
      throw new NotLiteral();
    } else value += ch;
  }
  throw new Unfinished();
}

function readList(text: string, at: number, depth: number): Read<Value[]> {
  const value: Value[] = [];
  let i = skipSpace(text, at + 1);
  while (text[i] !== "]") {
    const item = readLiteral(text, i, depth + 1);
    value.push(item.value);
    i = skipSpace(text, item.end);
    if (text[i] === ",") i = skipSpace(text, i + 1);
    else if (i >= text.length) throw new Unfinished();
    else if (text[i] !== "]") throw new NotLiteral();
  }
  return { value, end: i + 1 };
}

function readObject(text: string, at: number, depth: number): Read<Value> {
  const entries: [string, Value][] = [];
  let i = skipSpace(text, at + 1);
  while (text[i] !== "}") {
    if (i >= text.length) throw new Unfinished();
    let key: Read<string>;
    if (text[i] === '"' || text[i] === "'") key = readString(text, i);
    else {
      const word = match(PROP_AT, text, i)?.[0];
      if (word === undefined) throw new NotLiteral();
      key = { value: word, end: i + word.length };
    }
    i = skipSpace(text, key.end);
    if (i >= text.length) throw new Unfinished();
    if (text[i] !== ":") throw new NotLiteral();
    const item = readLiteral(text, skipSpace(text, i + 1), depth + 1);
    entries.push([key.value, item.value]);
    i = skipSpace(text, item.end);
    if (text[i] === ",") i = skipSpace(text, i + 1);
    else if (i >= text.length) throw new Unfinished();
    else if (text[i] !== "}") throw new NotLiteral();
  }
  // fromEntries defines each key as its own, so "__proto__" is only a name.
  return { value: Object.fromEntries(entries), end: i + 1 };
}

function readLiteral(text: string, at: number, depth: number): Read<Value> {
  const ch = text[at];
  if (ch === undefined) throw new Unfinished();
  if (depth > MAX_NESTING) throw new NotLiteral();
  if (ch === '"' || ch === "'" || ch === "`") return readString(text, at);
  if (ch === "[") return readList(text, at, depth);
  if (ch === "{") return readObject(text, at, depth);
  const number = match(NUMBER_AT, text, at)?.[0];
  if (number !== undefined) {
    // One that would print otherwise stays text: a table shows what was written.
    const value = String(Number(number)) === number ? Number(number) : number;
    return { value, end: at + number.length };
  }
  const word = match(WORD_AT, text, at)?.[0];
  if (word === undefined) throw new NotLiteral();
  return {
    value: word === "true" ? true : word === "false" ? false : null,
    end: at + word.length,
  };
}

// The brace that closes the one at `at`; braces in strings do not count.
function closingBrace(text: string, at: number): number {
  let depth = 0;
  for (let i = at; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === '"' || ch === "'" || ch === "`") {
      const end = text.indexOf(ch, i + 1);
      if (end === -1) throw new Unfinished();
      i = end;
    } else if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  throw new Unfinished();
}

function readBraced(text: string, at: number): Read<Value> {
  try {
    const read = readLiteral(text, skipSpace(text, at + 1), 0);
    const end = skipSpace(text, read.end);
    if (end >= text.length) throw new Unfinished();
    if (text[end] === "}") return { value: read.value, end: end + 1 };
  } catch (error) {
    if (!(error instanceof NotLiteral)) throw error;
  }
  const end = closingBrace(text, at) + 1;
  return { value: text.slice(at, end), end };
}

interface OpenTag {
  name: PartName;
  props: Map<string, Value>;
  end: number;
  selfClosing: boolean;
}

// The tag at `at`. When none of ours starts there or it is malformed: how far
// the read went.
function readOpenTag(text: string, at: number): OpenTag | number {
  const name = match(NAME_AT, text, at)?.[1];
  if (name === undefined || !isPartName(name)) return at + 1;
  const props = new Map<string, Value>();
  let i = at + 1 + name.length;
  for (;;) {
    i = skipSpace(text, i);
    const ch = text[i];
    if (ch === undefined) throw new Unfinished();
    if (ch === ">") return { name, props, end: i + 1, selfClosing: false };
    if (ch === "/") {
      if (text[i + 1] === undefined) throw new Unfinished();
      if (text[i + 1] !== ">") return i + 2;
      return { name, props, end: i + 2, selfClosing: true };
    }
    const prop = match(PROP_AT, text, i)?.[0];
    if (prop === undefined) return i;
    i = skipSpace(text, i + prop.length);
    if (text[i] !== "=") {
      props.set(prop, true);
      continue;
    }
    i = skipSpace(text, i + 1);
    const quote = text[i];
    if (quote === undefined) throw new Unfinished();
    if (quote === '"' || quote === "'") {
      // As in JSX, a backslash in a quoted attribute is a backslash.
      const end = text.indexOf(quote, i + 1);
      if (end === -1) throw new Unfinished();
      props.set(prop, text.slice(i + 1, end));
      i = end + 1;
    } else if (quote === "{") {
      const read = readBraced(text, i);
      props.set(prop, read.value);
      i = read.end;
    } else return i;
  }
}

// Where the code that starts at `at` ends, or `at` if none starts there. A tag
// in code is code.
function skipCode(text: string, at: number): number {
  if (at === 0 || text[at - 1] === "\n") {
    const fence = match(FENCE_AT, text, at)?.[1];
    if (fence !== undefined) {
      const closer = new RegExp(
        `\\n[ \\t]*\\${fence[0]}{${fence.length},}[ \\t]*(?=\\n|$)`,
        "g",
      );
      closer.lastIndex = at;
      return closer.exec(text) === null ? text.length : closer.lastIndex;
    }
  }
  const run = match(TICKS_AT, text, at)?.[0].length;
  if (run === undefined) return at;
  // A span ends at a run of the same length on the same line.
  const end = new RegExp(`\\n|(?<!\`)\`{${run}}(?!\`)`, "g");
  end.lastIndex = at + run;
  const found = end.exec(text);
  return found === null || found[0] === "\n" ? at + run : end.lastIndex;
}

function tryOpenTag(text: string, at: number): OpenTag | number | "unfinished" {
  try {
    return readOpenTag(text, at);
  } catch (error) {
    if (error instanceof Unfinished) return "unfinished";
    throw error;
  }
}

interface Scan {
  /** Each open tag outside code, by where it starts, in order. */
  tags: Map<number, OpenTag>;
  closers: Map<number, { at: number; end: number }>;
  /** Where the text ends inside a tag. */
  unfinished: Set<number>;
}

// One pass over the text, as the Python reader makes: the open tags and the
// closer of each, paired with a stack for each name. The budget keeps openers
// that never close from costing more than the length does.
function scan(text: string): Scan {
  const found: Scan = {
    tags: new Map(),
    closers: new Map(),
    unfinished: new Set(),
  };
  const open = new Map<string, number[]>();
  let left = 16 * text.length + 10_000;
  for (let i = 0; i < text.length && left > 0; ) {
    const code = skipCode(text, i);
    if (code > i || text[i] !== "<") {
      i = Math.max(code, i + 1);
      continue;
    }
    const close = match(CLOSE_AT, text, i);
    if (close !== null && isPartName(close[1] as string)) {
      const from = open.get(close[1] as string)?.pop();
      const end = i + close[0].length;
      if (from !== undefined) found.closers.set(from, { at: i, end });
      i = end;
      continue;
    }
    const tag = tryOpenTag(text, i);
    if (tag === "unfinished") {
      // The rest of the text is inside this tag: nothing open before it closes.
      open.clear();
      found.unfinished.add(i);
      left -= text.length - i;
      i += 1;
    } else if (typeof tag === "number") {
      left -= tag - i;
      i += 1;
    } else {
      left -= tag.end - i;
      found.tags.set(i, tag);
      if (!tag.selfClosing) {
        const stack = open.get(tag.name);
        if (stack === undefined) open.set(tag.name, [i]);
        else stack.push(i);
      }
      i = tag.end;
    }
  }
  return found;
}

function partFrom(
  text: string,
  { closers }: Scan,
  at: number,
  tag: OpenTag,
): Part {
  const { name, props, selfClosing } = tag;
  const close = closers.get(at);
  return {
    name,
    props,
    inner: selfClosing ? "" : text.slice(tag.end, close?.at),
    start: at,
    end: selfClosing ? tag.end : (close?.end ?? text.length),
    closed: selfClosing || close !== undefined,
  };
}

/** The name of the part a tag at `at` starts, finished or not. */
export function partNameAt(text: string, at: number): PartName | null {
  const name = match(NAME_AT, text, at)?.[1];
  return name !== undefined && isPartName(name) ? name : null;
}

/**
 * Reads the parts of one text, however many are asked for, in one pass. For a
 * tag's start: "unfinished" when the text ends inside the tag, null when there
 * is no part there and the text is only text.
 */
export function partReader(
  text: string,
): (at: number) => Part | "unfinished" | null {
  const found = scan(text);
  return (at) => {
    const tag = found.tags.get(at);
    if (tag !== undefined) return partFrom(text, found, at, tag);
    return found.unfinished.has(at) ? "unfinished" : null;
  };
}

/** The part whose tag starts at `at`. */
export const readPart = (
  text: string,
  at: number,
): Part | "unfinished" | null => partReader(text)(at);

const isOneOf =
  <T extends PartName>(names: readonly T[]) =>
  (name: PartName | null): name is T =>
    (names as readonly (PartName | null)[]).includes(name);
export const isBlockPart = isOneOf<BlockPart>(BLOCK_PARTS);
export const isInlinePart = isOneOf<InlinePart>(INLINE_PARTS);

/** The parts named `name` among the direct content of another part. */
export function childParts(source: string, name: PartName): Part[] {
  const found = scan(source);
  const parts: Part[] = [];
  let end = 0;
  for (const [at, tag] of found.tags) {
    // What a part holds is not a direct child.
    if (at < end) continue;
    const part = partFrom(source, found, at, tag);
    end = part.end;
    if (part.name === name) parts.push(part);
  }
  return parts;
}
