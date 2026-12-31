import { describe, expect, it } from "vitest";
import { chartOf, scaleOf, slicesOf, type ChartData } from "./chart-data";
import { readPart } from "./read";

const chart = (tag: string): ChartData | null => {
  const part = readPart(tag, 0);
  if (part === null || part === "unfinished") throw new Error("not a part");
  return chartOf(part);
};

describe("chartOf", () => {
  it.each<[string, string, ChartData | null]>([
    [
      "the columns it names",
      `<Chart type="line" x="day" y={["ok"]} data={[{day: "Mon", ok: 1, bad: 2}, {day: "Tue", ok: "3"}]} />`,
      {
        kind: "line",
        labels: ["Mon", "Tue"],
        series: [{ name: "ok", values: [1, 3] }],
      },
    ],
    [
      "every column with numbers when it names none",
      `<Chart data={[{day: "Mon", ok: 1, note: "x"}, {day: "Tue", ok: null}]} />`,
      {
        kind: "bar",
        labels: ["Mon", "Tue"],
        series: [{ name: "ok", values: [1, null] }],
      },
    ],
    [
      "rows as lists",
      `<Chart type="pie" columns={["a", "n"]} rows={[["x", 2]]} />`,
      { kind: "pie", labels: ["x"], series: [{ name: "n", values: [2] }] },
    ],
    ["nothing without numbers", `<Chart data={[{a: "x"}]} />`, null],
    ["nothing without data", `<Chart type="bar" data={rows} />`, null],
  ])("takes %s", (_name, tag, expected) => {
    expect(chart(tag)).toEqual(expected);
  });
});

describe("scaleOf", () => {
  it.each<[string, ChartData["kind"], (number | null)[], number[]]>([
    ["bars from zero", "bar", [12, 18, null], [0, 5, 10, 15, 20]],
    ["bars below zero", "bar", [-3, 5], [-4, -2, 0, 2, 4, 6]],
    ["fractions without rounding dust", "bar", [0.3], [0, 0.1, 0.2, 0.3]],
    [
      "a line that moves far from zero",
      "line",
      [1001, 1009],
      [1000, 1002, 1004, 1006, 1008, 1010],
    ],
    ["nothing but zeros", "bar", [0, 0], [0, 1]],
    [
      "values close for their size",
      "line",
      [1767225600000, 1767225600004],
      [0, 1, 2, 3, 4].map((n) => 1767225600000 + n),
    ],
  ])("draws %s", (_name, kind, values, ticks) => {
    const data = { kind, labels: [], series: [{ name: "n", values }] };
    expect(scaleOf(data).ticks).toEqual(ticks);
  });
});

it("slicesOf keeps the largest and adds up the rest", () => {
  const values = [5, 1, 30, 20, 10, 2, 32, -4];
  const data: ChartData = {
    kind: "pie",
    labels: ["a", "b", "c", "d", "e", "f", "g", "h"],
    series: [{ name: "n", values }],
  };
  expect(slicesOf(data).map(({ name, share }) => [name, share])).toEqual([
    ["a", 5],
    ["c", 30],
    ["d", 20],
    ["e", 10],
    ["f", 2],
    ["g", 32],
    ["Other", 1],
  ]);
});
