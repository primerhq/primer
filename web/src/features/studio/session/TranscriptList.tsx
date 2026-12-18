// The virtualized transcript. Powered by @tanstack/react-virtual: it mounts
// ONLY the visible rows (+ overscan), never 20,000+ DOM nodes. Pending gate
// cards are tethered directly beneath their matching tool_call item;
// unanchored gates land at the end of the active turn. Optimistic rows and
// <ActiveStreamingTurn /> sit at the tail.
//
// Follow-bottom is smart: a passive scroll listener pauses auto-follow once the
// user scrolls more than 80px away from the bottom and shows a calm "Jump to
// latest" button; a ResizeObserver keeps the view pinned to the bottom while
// following, without synchronous reflow thrashing.
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { ArrowDown } from "lucide-react";
import { Button } from "@/components/ui";
import {
  ActiveStreamingTurn,
  AssistantTurnRow,
  LifecycleDivider,
  ThoughtBlock,
  UserTurnRow,
} from "./TurnRows";
import { ToolCallCard } from "./ToolCallCard";
import { GateCard, type GateInfo } from "./GateCard";
import {
  dismissOptimisticMessage,
  retryOptimisticMessage,
  useCompletedItems,
  useOptimisticMessages,
  useSessionIds,
  type TranscriptItem,
} from "./session-store";

type Row =
  | { kind: "load-earlier" }
  | { kind: "item"; item: TranscriptItem }
  | { kind: "gate"; gate: GateInfo }
  | { kind: "optimistic"; clientId: string }
  | { kind: "streaming" };

const FOLLOW_THRESHOLD_PX = 80;

export interface TranscriptListProps {
  gates: GateInfo[];
  canDecide: boolean;
  hasOlder: boolean;
  onLoadEarlier: () => void;
  onGateResolved: () => void;
  /** Opens the trace drawer, optionally pinned to one turn's ordinal. */
  onOpenTrace?: (turnNo?: number) => void;
}

export function TranscriptList({
  gates,
  canDecide,
  hasOlder,
  onLoadEarlier,
  onGateResolved,
  onOpenTrace,
}: TranscriptListProps) {
  const completedItems = useCompletedItems();
  const optimisticMessages = useOptimisticMessages();
  const sessionIds = useSessionIds();
  const parentRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);

  const rows = useMemo<Row[]>(() => {
    const out: Row[] = [];
    if (hasOlder) out.push({ kind: "load-earlier" });
    const anchored = new Set<string>();
    for (const item of completedItems) {
      out.push({ kind: "item", item });
      if (item.kind === "tool") {
        const gate = gates.find(
          (g) =>
            g.kind === "approval" &&
            g.tool_call_id === item.item.id &&
            !anchored.has(g.tool_call_id),
        );
        if (gate != null) {
          out.push({ kind: "gate", gate });
          anchored.add(gate.tool_call_id);
        }
      }
    }
    // Unanchored gates land at the end of the active turn (before optimistic
    // rows and the streaming turn).
    for (const gate of gates) {
      if (!anchored.has(gate.tool_call_id)) out.push({ kind: "gate", gate });
    }
    for (const msg of optimisticMessages)
      out.push({ kind: "optimistic", clientId: msg.clientId });
    out.push({ kind: "streaming" });
    return out;
  }, [completedItems, gates, optimisticMessages, hasOlder]);

  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => parentRef.current,
    estimateSize: () => 110,
    overscan: 6,
  });

  const scrollToBottom = useCallback(() => {
    const el = parentRef.current;
    if (el != null) el.scrollTop = el.scrollHeight;
  }, []);

  // Passive scroll listener: pause auto-follow when the user scrolls away.
  useEffect(() => {
    const el = parentRef.current;
    if (el == null) return undefined;
    const onScroll = (): void => {
      const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
      setFollow(distance <= FOLLOW_THRESHOLD_PX);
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

  const virtualItems = virtualizer.getVirtualItems();
  const optimisticById = new Map(
    optimisticMessages.map((m) => [m.clientId, m]),
  );

  const renderRow = (row: Row): ReactNode => {
    switch (row.kind) {
      case "load-earlier":
        return (
          <div className="flex justify-center py-2">
            <Button variant="ghost" size="sm" onClick={onLoadEarlier}>
              Load earlier messages
            </Button>
          </div>
        );
      case "item":
        return <ItemRow item={row.item} onOpenTrace={onOpenTrace} />;
      case "gate":
        return (
          <GateCard
            gate={row.gate}
            sessionId={sessionIds?.sid ?? ""}
            canDecide={canDecide}
            onResolved={onGateResolved}
          />
        );
      case "optimistic": {
        const msg = optimisticById.get(row.clientId);
        if (msg == null) return null;
        return (
          <UserTurnRow
            text={msg.text}
            attachments={msg.attachments}
            createdAt={msg.createdAt}
            optimistic={msg}
            onRetry={() => {
              if (sessionIds != null) {
                retryOptimisticMessage(
                  sessionIds.wid,
                  sessionIds.sid,
                  row.clientId,
                );
              }
            }}
            onDismiss={() => {
              if (sessionIds != null) {
                dismissOptimisticMessage(
                  sessionIds.wid,
                  sessionIds.sid,
                  row.clientId,
                );
              }
            }}
          />
        );
      }
      case "streaming":
        return <ActiveStreamingTurn />;
      default:
        return null;
    }
  };

  return (
    <div className="relative min-h-0 flex-1">
      <div
        ref={parentRef}
        className="h-full overflow-y-auto px-4 py-3"
        data-testid="transcript-scroll"
      >
        <div
          ref={contentRef}
          className="relative min-w-full"
          style={{ height: `${virtualizer.getTotalSize()}px` }}
        >
          {virtualItems.map((virtualRow) => {
            const row = rows[virtualRow.index];
            if (row == null) return null;
            return (
              <div
                key={virtualRow.key}
                data-index={virtualRow.index}
                ref={virtualizer.measureElement}
                className="absolute top-0 left-0 w-full"
                style={{ transform: `translateY(${virtualRow.start}px)` }}
              >
                {renderRow(row)}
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

// Render one durable transcript item.
function ItemRow({
  item,
  onOpenTrace,
}: {
  item: TranscriptItem;
  onOpenTrace?: (turnNo?: number) => void;
}) {
  switch (item.kind) {
    case "user":
      return (
        <UserTurnRow
          text={item.text}
          attachments={item.attachments}
          createdAt={item.createdAt}
          steered={item.steered}
        />
      );
    case "assistant":
      return (
        <AssistantTurnRow
          text={item.text}
          onOpenTrace={
            onOpenTrace != null
              ? () => onOpenTrace(item.turnNo ?? undefined)
              : undefined
          }
        />
      );
    case "thought":
      return <ThoughtBlock text={item.text} />;
    case "tool":
      return <ToolCallCard item={item.item} />;
    case "lifecycle":
      return <LifecycleDivider item={item} />;
    case "legacy":
      // Respect the row's role: a legacy assistant row renders as assistant
      // prose, a legacy user row as a user bubble.
      return item.role === "assistant" ? (
        <AssistantTurnRow text={item.text} />
      ) : (
        <UserTurnRow text={item.text} attachments={[]} createdAt="" />
      );
    default:
      return null;
  }
}
