import { describe, expect, it, afterEach, vi } from "vitest";
import { formatFullDate, formatRelativeDate } from "./format-date";

const NOW = Date.parse("2026-12-12T18:53:39Z");

afterEach(() => {
  vi.useRealTimers();
});

describe("formatRelativeDate", () => {
  it("renders a short relative age for recent timestamps", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
    expect(formatRelativeDate("2026-12-12T18:53:20Z")).toBe("just now");
    expect(formatRelativeDate("2026-12-12T18:48:39Z")).toBe("5m ago");
    expect(formatRelativeDate("2026-12-12T15:53:39Z")).toBe("3h ago");
    expect(formatRelativeDate("2026-12-06T18:53:39Z")).toBe("6d ago");
  });

  it("falls back to a readable date once the age passes a month", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
    // 40 days back: past the 30-day relative window, so an absolute date
    // (month + year), not a relative "Xd ago".
    const out = formatRelativeDate("2026-11-02T18:53:39Z");
    expect(out).toMatch(/Nov/);
    expect(out).toMatch(/2026/);
    expect(out).not.toMatch(/ago/);
  });

  it("returns a dash for a missing or unparseable value", () => {
    expect(formatRelativeDate(null)).toBe("-");
    expect(formatRelativeDate(undefined)).toBe("-");
    expect(formatRelativeDate("not-a-date")).toBe("-");
  });
});

describe("formatFullDate", () => {
  it("renders the full locale-readable instant", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
    const out = formatFullDate("2026-12-12T18:53:39Z");
    // The date part is stable; the hour depends on the machine timezone, so
    // only assert a 12-hour clock time rather than a specific hour.
    expect(out).toMatch(/Dec 12, 2026/);
    expect(out).toMatch(/\d{1,2}:\d{2}\s*(AM|PM)/);
  });

  it("returns an empty string for a missing or unparseable value", () => {
    expect(formatFullDate(null)).toBe("");
    expect(formatFullDate(undefined)).toBe("");
    expect(formatFullDate("not-a-date")).toBe("");
  });
});
