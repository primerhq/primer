// What a chart draws, worked out of the loose values an agent wrote.
import type { Part, Value } from "./read";
import { firstText, numberOf, rowsOf, textOf } from "./values";

export interface Series {
  name: string;
  /** One for each label; null leaves a gap. */
  values: (number | null)[];
}

export interface ChartData {
  kind: "bar" | "line" | "pie";
  labels: string[];
  series: Series[];
}

/** As many colours as there are: what is past them is in the table only. */
export const MAX_SERIES = 6;

function namesOf(value: Value | undefined): string[] {
  if (Array.isArray(value)) return value.map(textOf);
  return value === undefined ? [] : [textOf(value)];
}

export function chartOf(part: Part): ChartData | null {
  const read = rowsOf(part);
  if (read === null) return null;
  const { columns, rows } = read;
  const x = Math.max(0, columns.indexOf(firstText(part, "x")));
  const wanted = namesOf(part.props.get("y"));
  const series = columns
    .map((name, i) => ({ name, i }))
    .filter(({ name, i }) =>
      wanted.length > 0 ? wanted.includes(name) : i !== x,
    )
    .map(({ name, i }) => ({
      name,
      values: rows.map((row) => numberOf(row[i])),
    }))
    .filter(({ values }) => values.some((value) => value !== null));
  if (series.length === 0) return null;
  const type = firstText(part, "type", "kind").toLowerCase();
  const kind = type === "line" || type === "pie" ? type : "bar";
  return { kind, labels: rows.map((row) => textOf(row[x])), series };
}

export interface Scale {
  low: number;
  high: number;
  ticks: number[];
}

const STEPS = [1, 2, 2.5, 5, 10];

// For values too close for their size to have round ticks between them.
function flat(low: number, most: number): Scale {
  const high = most > low ? most : low + Math.max(1, Math.abs(low) * 1e-9);
  return { low, high, ticks: [low, high] };
}

/** Round ticks around the values. Bars start at zero, or their length lies. */
export function scaleOf({ kind, series }: ChartData): Scale {
  const values = series
    .flatMap((one) => one.values)
    .filter((value) => value !== null);
  const least = values.reduce((a, b) => Math.min(a, b));
  const most = values.reduce((a, b) => Math.max(a, b));
  const fromZero = kind === "bar" || least < most - least;
  const min = fromZero ? Math.min(0, least) : least;
  const max = fromZero ? Math.max(0, most) : most;
  const rough = (max - min) / 4;
  if (!Number.isFinite(rough) || rough === 0) return flat(min, max);
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = power * (STEPS.find((s) => s * power >= rough) ?? 10);
  const low = Math.floor(min / step);
  const count = Math.ceil(max / step) - low;
  // From whole steps: adding up fractions ends in 0.30000000000000004. Rounding
  // may still make two the same, and a chart keys and divides by them.
  const ticks = [
    ...new Set(
      Array.from({ length: count + 1 }, (_, i) =>
        Number(((low + i) * step).toPrecision(15)),
      ),
    ),
  ];
  if (ticks.length < 2) return flat(min, max);
  return { low: ticks[0] as number, high: ticks.at(-1) as number, ticks };
}

export interface Slice {
  name: string;
  value: number;
  /** Of the whole, 0 to 100. */
  share: number;
  /** The colour's number, or null for the rest taken together. */
  colour: number | null;
}

/** The first series as shares; the smallest past the colours are one. */
export function slicesOf({ labels, series }: ChartData): Slice[] {
  const all = (series[0]?.values ?? [])
    .map((value, i) => ({ name: labels[i] ?? "", value: value ?? 0 }))
    .filter(({ value }) => value > 0);
  const whole = all.reduce((sum, { value }) => sum + value, 0);
  const kept =
    all.length > MAX_SERIES
      ? new Set([...all].sort((a, b) => b.value - a.value).slice(0, MAX_SERIES))
      : new Set(all);
  const share = (value: number): number => (value / whole) * 100;
  const slices: Slice[] = all
    .filter((one) => kept.has(one))
    .map((one, i) => ({ ...one, share: share(one.value), colour: i + 1 }));
  const rest = all
    .filter((one) => !kept.has(one))
    .reduce((sum, { value }) => sum + value, 0);
  return rest === 0
    ? slices
    : [
        ...slices,
        { name: "Other", value: rest, share: share(rest), colour: null },
      ];
}
