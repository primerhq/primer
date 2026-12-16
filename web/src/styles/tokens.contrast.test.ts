import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

// Parse every oklch() token in the dark and light blocks of tokens.css and
// verify the WCAG 2.1 AA guarantees the design system claims:
//   - text ramp + accent + attention + semantic statuses >= 4.5:1 on
//     --bg, --bg-1 and --bg-2 in BOTH themes
//   - --accent-fg on --accent, --attention-fg on --attention >= 4.5:1
//   - --border-control >= 3.0:1 on --bg and --bg-1 (WCAG 1.4.11)
// If a token fails, adjust its lightness in tokens.css until this passes.

interface Oklch {
  l: number;
  c: number;
  h: number;
}

const css = readFileSync(
  path.join(path.dirname(fileURLToPath(import.meta.url)), "tokens.css"),
  "utf8",
);

function blockBody(selector: string): string {
  const i = css.indexOf(selector);
  expect(i, `selector not found: ${selector}`).toBeGreaterThanOrEqual(0);
  const start = css.indexOf("{", i);
  let depth = 0;
  for (let j = start; j < css.length; j++) {
    if (css[j] === "{") depth++;
    if (css[j] === "}") {
      depth--;
      if (depth === 0) return css.slice(start + 1, j);
    }
  }
  throw new Error(`unbalanced braces after ${selector}`);
}

function parseTokens(body: string): Record<string, Oklch> {
  const out: Record<string, Oklch> = {};
  const re =
    /--([\w-]+):\s*oklch\(([\d.]+)\s+([\d.]+)\s+([\d.]+)(?:\s*\/\s*([\d.]+))?\)\s*;/g;
  for (const m of body.matchAll(re)) {
    out[m[1] as string] = {
      l: Number(m[2]),
      c: Number(m[3]),
      h: Number(m[4]),
    };
  }
  return out;
}

// linear sRGB -> LMS (OKLab forward matrix, Ottosson / CSS Color 5).
const FORWARD = [
  [0.4122214708, 0.5363325363, 0.0514459929],
  [0.2119034982, 0.6806995451, 0.1073969566],
  [0.0883024619, 0.2817188376, 0.6299787005],
];

// Invert numerically (Gauss-Jordan) so the test never drifts from a
// hardcoded inverse.
function invert3(matrix: number[][]): number[][] {
  const a = matrix.map((row, i) => [
    ...row,
    ...([0, 1, 2] as const).map((j) => (i === j ? 1 : 0)),
  ]);
  for (let i = 0; i < 3; i++) {
    let pivot = i;
    for (let r = i + 1; r < 3; r++) {
      if (Math.abs(a[r]![i]!) > Math.abs(a[pivot]![i]!)) pivot = r;
    }
    [a[i], a[pivot]] = [a[pivot]!, a[i]!];
    const pv = a[i]![i]!;
    for (let j = 0; j < 6; j++) a[i]![j] = a[i]![j]! / pv;
    for (let r = 0; r < 3; r++) {
      if (r === i) continue;
      const f = a[r]![i]!;
      for (let j = 0; j < 6; j++) a[r]![j] = a[r]![j]! - f * a[i]![j]!;
    }
  }
  return a.map((row) => row.slice(3));
}

const INVERSE = invert3(FORWARD);

function relativeLuminance({ l, c, h }: Oklch): number {
  const hr = (h * Math.PI) / 180;
  const a = c * Math.cos(hr);
  const b = c * Math.sin(hr);
  const l1 = l + 0.3963377774 * a + 0.2158037573 * b;
  const m1 = l - 0.1055613458 * a - 0.0638541728 * b;
  const s1 = l - 0.0894841775 * a - 1.291485548 * b;
  const lms = [l1 ** 3, m1 ** 3, s1 ** 3];
  const rgb = INVERSE.map(
    (row) => row[0]! * lms[0]! + row[1]! * lms[1]! + row[2]! * lms[2]!,
  );
  const clamped = rgb.map((v) => Math.min(1, Math.max(0, v)));
  return 0.2126 * clamped[0]! + 0.7152 * clamped[1]! + 0.0722 * clamped[2]!;
}

function contrastRatio(fg: Oklch, bg: Oklch): number {
  const a = relativeLuminance(fg);
  const b = relativeLuminance(bg);
  const [hi, lo] = a >= b ? [a, b] : [b, a];
  return (hi! + 0.05) / (lo! + 0.05);
}

const dark = parseTokens(blockBody(':root,\n:root[data-theme="dark"]'));
const light = parseTokens(blockBody(':root[data-theme="light"]'));

const TEXT_TOKENS = [
  "text",
  "text-secondary",
  "text-muted",
  "accent",
  "attention",
  "success",
  "warn",
  "danger",
  "info",
] as const;

describe.each([
  ["dark", dark],
  ["light", light],
] as const)("tokens (%s theme)", (_name, tokens) => {
  test.each(TEXT_TOKENS)("--%s clears 4.5:1 on bg, bg-1, bg-2", (token) => {
    const fg = tokens[token];
    expect(fg).toBeDefined();
    for (const bgName of ["bg", "bg-1", "bg-2"]) {
      const bg = tokens[bgName];
      expect(bg).toBeDefined();
      expect(contrastRatio(fg!, bg!)).toBeGreaterThanOrEqual(4.5);
    }
  });

  test("--accent-fg on --accent clears 4.5:1", () => {
    expect(
      contrastRatio(tokens["accent-fg"]!, tokens["accent"]!),
    ).toBeGreaterThanOrEqual(4.5);
  });

  test("--attention-fg on --attention clears 4.5:1", () => {
    expect(
      contrastRatio(tokens["attention-fg"]!, tokens["attention"]!),
    ).toBeGreaterThanOrEqual(4.5);
  });

  test("--border-control clears 3.0:1 on bg and bg-1", () => {
    for (const bgName of ["bg", "bg-1"]) {
      expect(
        contrastRatio(tokens["border-control"]!, tokens[bgName]!),
      ).toBeGreaterThanOrEqual(3.0);
    }
  });
});
