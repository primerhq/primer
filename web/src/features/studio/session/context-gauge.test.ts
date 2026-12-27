import { describe, expect, it } from "vitest";
import { contextView, shortTokens } from "./context-gauge";

// A window of 100 tokens makes every position a percentage.
const small = { used: 60, window: 100, soft: 70, hard: 80, compactedTo: 0 };

const gauge = (over: Partial<Parameters<typeof contextView>[0]>) => {
  const view = contextView({ ...small, ...over });
  if (view?.kind !== "gauge") throw new Error("no gauge");
  return view.gauge;
};

describe("contextView", () => {
  // [from, to, dashed, past the first mark]
  it.each<[string, Parameters<typeof gauge>[0], unknown[]]>([
    ["no summary", {}, [[0, 60, false, false]]],
    [
      "past the first mark",
      { used: 75 },
      [
        [0, 70, false, false],
        [70, 75, false, true],
      ],
    ],
    [
      "after a summary",
      { compactedTo: 20 },
      [
        [0, 20, false, false],
        [20, 60, true, false],
      ],
    ],
    [
      "after a summary, past the first mark",
      { used: 75, compactedTo: 20 },
      [
        [0, 20, false, false],
        [20, 70, true, false],
        [70, 75, true, true],
      ],
    ],
    [
      "under what the summary was estimated at",
      { used: 10, compactedTo: 20 },
      [[0, 10, false, false]],
    ],
    [
      "without soft compaction",
      { used: 85, soft: null },
      [
        [0, 80, false, false],
        [80, 85, false, true],
      ],
    ],
    ["nothing used yet", { used: 0 }, []],
  ])("draws %s", (_, input, want) => {
    expect(
      gauge(input).segments.map((s) => [s.from, s.to, s.dashed, s.over]),
    ).toEqual(want);
  });

  it("shows 100% for a prompt over the window", () => {
    expect(gauge({ used: 130 }).percent).toBe(100);
  });

  it.each([
    [
      203_000,
      "62%, 162K of 262K tokens. Tidy up from 203K, summary from 229K.",
    ],
    [null, "62%, 162K of 262K tokens. Summary from 229K."],
  ])("says the use and the thresholds (soft %s)", (soft, text) => {
    expect(
      gauge({ used: 162_000, window: 262_000, soft, hard: 229_000 }).text,
    ).toBe(text);
  });

  it("names only the used tokens when the window is unknown", () => {
    expect(contextView({ ...small, used: 12_000, window: null })).toEqual({
      kind: "tokens",
      label: "12K used",
    });
    expect(contextView({ ...small, used: 0, window: null })).toBeNull();
  });

  it.each([
    [900, "900"],
    [262_144, "262K"],
    [1_000_000, "1M"],
    [1_048_576, "1M"],
  ])("writes %i tokens as %s", (tokens, label) => {
    expect(shortTokens(tokens)).toBe(label);
  });
});
