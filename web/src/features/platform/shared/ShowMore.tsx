import { useEffect, useRef } from "react";
import { Button } from "@/components/ui";

// The next page comes when the end of the list is scrolled into view; the
// button is there for the keyboard and for when that did not happen. Busy while
// the list is read again too: asking for a page would cut that short.
export function ShowMore({
  busy,
  byItself,
  onShow,
}: {
  busy: boolean;
  /** False after a failure: it would be asked again without end. */
  byItself: boolean;
  onShow: () => Promise<unknown>;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const end = ref.current;
    if (end == null || busy || !byItself) return;
    const seen = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) void onShow();
    });
    seen.observe(end);
    return () => seen.disconnect();
  }, [busy, byItself, onShow]);
  return (
    <div ref={ref} className="flex justify-center">
      <Button variant="ghost" busy={busy} onClick={() => void onShow()}>
        Show more
      </Button>
    </div>
  );
}
