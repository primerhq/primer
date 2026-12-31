// What the parts of an answer share: how they are called, and how the loose
// values an agent writes become text, numbers, tones and rows.
import type { ReactNode } from "react";
import type { Part, Value } from "./read";

export interface PartProps {
  part: Part;
  /** Draws markdown, parts included. */
  content: (source: string) => ReactNode;
  /** The tag as it was written, for a part that has nothing to draw. */
  written: ReactNode;
}

export function textOf(value: Value | undefined): string {
  if (value === undefined || value === null) return "";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

/** The first of these properties that says something. */
export function firstText(part: Part, ...names: string[]): string {
  return names.map((name) => textOf(part.props.get(name))).find(Boolean) ?? "";
}

export function numberOf(value: Value | undefined): number | null {
  if (typeof value !== "number" && typeof value !== "string") return null;
  if (typeof value === "string" && value.trim() === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export type Tone = "neutral" | "info" | "success" | "warn" | "danger";

const TONES: Record<string, Tone> = {
  bad: "danger",
  caution: "warn",
  danger: "danger",
  error: "danger",
  good: "success",
  info: "info",
  note: "info",
  ok: "success",
  success: "success",
  tip: "info",
  warn: "warn",
  warning: "warn",
};

export function toneOf(part: Part): Tone {
  const word = firstText(part, "tone", "type", "variant").toLowerCase();
  return Object.hasOwn(TONES, word) ? (TONES[word] as Tone) : "neutral";
}

// A table or a chart past this many cells would freeze the tab.
const MAX_CELLS = 20_000;

/** What a table or a chart was given to show. */
export const dataOf = (part: Part): Value | undefined =>
  part.props.get("data") ?? part.props.get("rows");

export interface Rows {
  columns: string[];
  rows: Value[][];
}

const isRecord = (value: Value): value is { [key: string]: Value } =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/**
 * The rows of a table or a chart: `data` (or `rows`) is a list of objects, or
 * a list of lists with their `columns`. Null when there is nothing to show, or
 * too much: the tag is then shown as written.
 */
export function rowsOf(part: Part): Rows | null {
  const data = dataOf(part);
  if (!Array.isArray(data) || data.length === 0) return null;
  const named = part.props.get("columns");
  const columns = Array.isArray(named)
    ? named.map(textOf)
    : [...new Set(data.filter(isRecord).flatMap((row) => Object.keys(row)))];
  if (columns.length === 0 || data.length * columns.length > MAX_CELLS) {
    return null;
  }
  const rows = data.map((row) =>
    columns.map((column, i) => {
      if (Array.isArray(row)) return row[i] ?? null;
      return isRecord(row) && Object.hasOwn(row, column)
        ? (row[column] as Value)
        : null;
    }),
  );
  return { columns, rows };
}
