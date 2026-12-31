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
function rowAt(matrix: number[][], i: number): number[] {
  const row = matrix[i];
  if (!row) throw new Error(`matrix row ${i} missing`);
  return row;
}

function cellAt(matrix: number[][], r: number, c: number): number {
  return rowAt(matrix, r)[c] ?? 0;
}

function invert3(matrix: number[][]): number[][] {
  const a = matrix.map((row, i) => [
    ...row,
    ...([0, 1, 2] as const).map((j) => (i === j ? 1 : 0)),
  ]);
  for (let i = 0; i < 3; i++) {
    let pivot = i;
    for (let r = i + 1; r < 3; r++) {
      if (Math.abs(cellAt(a, r, i)) > Math.abs(cellAt(a, pivot, i))) pivot = r;
    }
    const rowI = rowAt(a, i);
    const rowP = rowAt(a, pivot);
    if (rowI !== rowP) {
      const held = [...rowI];
      for (let j = 0; j < 6; j++) {
        rowI[j] = rowP[j] ?? 0;
        rowP[j] = held[j] ?? 0;
      }
    }
    const pv = cellAt(a, i, i);
    const pivotRow = rowAt(a, i);
    for (let j = 0; j < 6; j++) pivotRow[j] = (pivotRow[j] ?? 0) / pv;
    for (let r = 0; r < 3; r++) {
      if (r === i) continue;
      const rowR = rowAt(a, r);
      const f = rowR[i] ?? 0;
      const base = rowAt(a, i);
      for (let j = 0; j < 6; j++) rowR[j] = (rowR[j] ?? 0) - f * (base[j] ?? 0);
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
  const [lms0 = 0, lms1 = 0, lms2 = 0] = [l1 ** 3, m1 ** 3, s1 ** 3];
  const rgb = INVERSE.map((row) => {
    const [r0 = 0, r1 = 0, r2 = 0] = row;
    return r0 * lms0 + r1 * lms1 + r2 * lms2;
  });
  const [c0 = 0, c1 = 0, c2 = 0] = rgb.map((v) => Math.min(1, Math.max(0, v)));
  return 0.2126 * c0 + 0.7152 * c1 + 0.0722 * c2;
}

function contrastRatio(fg: Oklch, bg: Oklch): number {
  const a = relativeLuminance(fg);
  const b = relativeLuminance(bg);
  const hi = Math.max(a, b);
  const lo = Math.min(a, b);
  return (hi + 0.05) / (lo + 0.05);
}

const dark = parseTokens(blockBody(':root,\n:root[data-theme="dark"]'));
const light = parseTokens(blockBody(':root[data-theme="light"]'));

// A token read that fails loudly when the CSS drops one: no assertion,
// no silent undefined flowing into the math.
function requireToken(tokens: Record<string, Oklch>, name: string): Oklch {
  const token = tokens[name];
  if (token == null) throw new Error(`token --${name} is missing`);
  return token;
}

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
    const fg = requireToken(tokens, token);
    for (const bgName of ["bg", "bg-1", "bg-2"]) {
      expect(
        contrastRatio(fg, requireToken(tokens, bgName)),
      ).toBeGreaterThanOrEqual(4.5);
    }
  });

  test("--accent-fg on --accent clears 4.5:1", () => {
    expect(
      contrastRatio(
        requireToken(tokens, "accent-fg"),
        requireToken(tokens, "accent"),
      ),
    ).toBeGreaterThanOrEqual(4.5);
  });

  test("--attention-fg on --attention clears 4.5:1", () => {
    expect(
      contrastRatio(
        requireToken(tokens, "attention-fg"),
        requireToken(tokens, "attention"),
      ),
    ).toBeGreaterThanOrEqual(4.5);
  });

  test("--border-control clears 3.0:1 on bg and bg-1", () => {
    for (const bgName of ["bg", "bg-1"]) {
      expect(
        contrastRatio(
          requireToken(tokens, "border-control"),
          requireToken(tokens, bgName),
        ),
      ).toBeGreaterThanOrEqual(3.0);
    }
  });
});

// Multiplexed Chat lane colours (see tokens.css). Per lane n: the text and
// status tokens clear 4.5:1 on lane-${n}-tint, and lane-${n} itself clears
// 3.0:1 on its own tint.
const LANE_TEXT_TOKENS = [
  "text",
  "text-secondary",
  "text-muted",
  "attention",
  "danger",
] as const;

const LANE_NUMBERS = [1, 2, 3, 4, 5, 6] as const;

describe.each([
  ["dark", dark],
  ["light", light],
] as const)("lane tokens (%s theme)", (_name, tokens) => {
  test.each(LANE_NUMBERS)("lane-%i-tint keeps text tokens >= 4.5:1", (n) => {
    const bg = requireToken(tokens, `lane-${n}-tint`);
    for (const token of LANE_TEXT_TOKENS) {
      expect(
        contrastRatio(requireToken(tokens, token), bg),
      ).toBeGreaterThanOrEqual(4.5);
    }
  });

  test.each(LANE_NUMBERS)("lane-%i clears 3.0:1 on its own tint", (n) => {
    expect(
      contrastRatio(
        requireToken(tokens, `lane-${n}`),
        requireToken(tokens, `lane-${n}-tint`),
      ),
    ).toBeGreaterThanOrEqual(3.0);
  });
});
