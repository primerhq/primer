import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { useViewport } from "./use-viewport";

// A controllable matchMedia fake: each query maps to a mutable boolean and
// the listeners set lets a test fire the "change" event by hand, exactly
// like a real breakpoint crossing.
function makeFakeMatchMedia() {
  const state: Record<string, boolean> = {};
  const listeners = new Map<string, Set<() => void>>();
  const matchMedia = (query: string): MediaQueryList =>
    ({
      media: query,
      matches: state[query] ?? false,
      addEventListener: (_type: string, cb: () => void) => {
        if (!listeners.has(query)) listeners.set(query, new Set());
        listeners.get(query)?.add(cb);
      },
      removeEventListener: (_type: string, cb: () => void) => {
        listeners.get(query)?.delete(cb);
      },
      dispatchEvent: () => true,
    }) as unknown as MediaQueryList;
  const set = (query: string, matches: boolean): void => {
    state[query] = matches;
    for (const cb of listeners.get(query) ?? []) cb();
  };
  return { matchMedia, set };
}

const MOBILE = "(max-width: 767px)";
const SMALL = "(max-width: 639px)";

describe("useViewport", () => {
  const original = window.matchMedia;
  afterEach(() => {
    window.matchMedia = original;
    vi.restoreAllMocks();
  });

  it("reports desktop at wide widths", () => {
    const fake = makeFakeMatchMedia();
    window.matchMedia = fake.matchMedia as unknown as typeof window.matchMedia;
    const { result } = renderHook(() => useViewport());
    expect(result.current).toEqual({ isMobile: false, isSmallPhone: false });
  });

  it("reports mobile below 768px", () => {
    const fake = makeFakeMatchMedia();
    fake.set(MOBILE, true);
    window.matchMedia = fake.matchMedia as unknown as typeof window.matchMedia;
    const { result } = renderHook(() => useViewport());
    expect(result.current.isMobile).toBe(true);
    expect(result.current.isSmallPhone).toBe(false);
  });

  it("reports a small phone below 640px", () => {
    const fake = makeFakeMatchMedia();
    fake.set(MOBILE, true);
    fake.set(SMALL, true);
    window.matchMedia = fake.matchMedia as unknown as typeof window.matchMedia;
    const { result } = renderHook(() => useViewport());
    expect(result.current).toEqual({ isMobile: true, isSmallPhone: true });
  });

  it("re-renders only when a breakpoint is crossed", () => {
    const fake = makeFakeMatchMedia();
    window.matchMedia = fake.matchMedia as unknown as typeof window.matchMedia;
    const { result, rerender } = renderHook(() => useViewport());
    expect(result.current.isMobile).toBe(false);

    // Crossing the 768px breakpoint fires the change listeners and the
    // hook re-renders with the new value.
    act(() => fake.set(MOBILE, true));
    expect(result.current.isMobile).toBe(true);

    // A plain re-render (no crossing) keeps the value stable.
    rerender();
    expect(result.current.isMobile).toBe(true);

    act(() => fake.set(MOBILE, false));
    expect(result.current.isMobile).toBe(false);
  });
});
