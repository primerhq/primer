import { useSyncExternalStore } from "react";

// matchMedia-driven breakpoint state. The subscription fires ONLY when a
// query result changes (a breakpoint crossing), never per resize pixel, so
// a drag-resize never thrashes React renders.
function watch(query: string, onStoreChange: () => void): () => void {
  if (
    typeof window === "undefined" ||
    typeof window.matchMedia !== "function"
  ) {
    return () => undefined;
  }
  const mql = window.matchMedia(query);
  mql.addEventListener("change", onStoreChange);
  return () => mql.removeEventListener("change", onStoreChange);
}

function snapshot(query: string): boolean {
  if (
    typeof window === "undefined" ||
    typeof window.matchMedia !== "function"
  ) {
    return false;
  }
  return window.matchMedia(query).matches;
}

const MOBILE_QUERY = "(max-width: 767px)";
const SMALL_PHONE_QUERY = "(max-width: 639px)";

export interface Viewport {
  /** True below the 768px desktop breakpoint. */
  isMobile: boolean;
  /** True below the 640px tablet breakpoint (the touch-target regime). */
  isSmallPhone: boolean;
}

// The one viewport hook: components read these two booleans and never touch
// resize events or raw matchMedia again.
export function useViewport(): Viewport {
  const isMobile = useSyncExternalStore(
    (cb) => watch(MOBILE_QUERY, cb),
    () => snapshot(MOBILE_QUERY),
    () => false,
  );
  const isSmallPhone = useSyncExternalStore(
    (cb) => watch(SMALL_PHONE_QUERY, cb),
    () => snapshot(SMALL_PHONE_QUERY),
    () => false,
  );
  return { isMobile, isSmallPhone };
}
