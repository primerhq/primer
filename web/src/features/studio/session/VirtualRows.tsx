// A long list of rows of any height that stays at its end while it grows.
// Powered by @tanstack/react-virtual: it mounts ONLY the visible rows (+
// overscan), never 20,000+ DOM nodes.
//
// Follow-bottom is smart: a passive scroll listener pauses auto-follow once the
// user scrolls more than 80px away from the bottom and shows a calm "Jump to
// latest" button; a ResizeObserver keeps the view pinned to the bottom while
// following, without synchronous reflow thrashing.
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { ArrowDown } from "lucide-react";
import { Button } from "@/components/ui";

const FOLLOW_THRESHOLD_PX = 80;

export function VirtualRows({
  keys,
  renderRow,
  testId,
}: {
  /** One stable key per row, in order. */
  keys: string[];
  renderRow: (index: number) => ReactNode;
  testId: string;
}) {
  const parentRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);

  const getItemKey = useCallback(
    (index: number) => keys[index] ?? index,
    [keys],
  );

  const virtualizer = useVirtualizer({
    count: keys.length,
    getScrollElement: () => parentRef.current,
    estimateSize: () => 110,
    overscan: 6,
    getItemKey,
  });

  const scrollToBottom = useCallback(() => {
    const el = parentRef.current;
    if (el != null) el.scrollTop = el.scrollHeight;
  }, []);

  // Passive scroll listener: pause auto-follow when the user scrolls away. A
  // scroll event on a content height not seen before is the list measuring its
  // rows (or a new row), not the reader: the observer below re-pins it.
  useEffect(() => {
    const el = parentRef.current;
    if (el == null) return undefined;
    let height = 0;
    const onScroll = (): void => {
      const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
      if (distance <= FOLLOW_THRESHOLD_PX) setFollow(true);
      else if (el.scrollHeight === height) setFollow(false);
      height = el.scrollHeight;
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => el.removeEventListener("scroll", onScroll);
  }, []);

  // While following, keep pinned to the bottom as the content grows. The
  // observer watches the scroll CONTENT (whose height is the virtualizer's
  // total size), not the fixed-size viewport, so a growing transcript re-pins
  // without polling or synchronous reflow thrashing.
  useEffect(() => {
    if (!follow) return undefined;
    const content = contentRef.current;
    if (content == null) return undefined;
    const observer = new ResizeObserver(() => {
      scrollToBottom();
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, [follow, scrollToBottom]);

  return (
    <div className="relative min-h-0 flex-1">
      <div
        ref={parentRef}
        className="h-full overflow-y-auto px-4 py-3"
        data-testid={testId}
      >
        <div
          ref={contentRef}
          className="relative min-w-full"
          style={{ height: `${virtualizer.getTotalSize()}px` }}
        >
          {virtualizer.getVirtualItems().map((virtualRow) => {
            return (
              <div
                key={virtualRow.key}
                data-index={virtualRow.index}
                ref={virtualizer.measureElement}
                className="absolute top-0 left-0 w-full"
                style={{ transform: `translateY(${virtualRow.start}px)` }}
              >
                {renderRow(virtualRow.index)}
              </div>
            );
          })}
        </div>
      </div>
      {!follow ? (
        <Button
          variant="secondary"
          size="icon"
          aria-label="Jump to latest"
          onClick={() => {
            setFollow(true);
            scrollToBottom();
          }}
          className="absolute bottom-4 left-1/2 -translate-x-1/2 rounded-full"
        >
          <ArrowDown aria-hidden="true" size={16} />
        </Button>
      ) : null}
    </div>
  );
}
