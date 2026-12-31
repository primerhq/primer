// The transcript of one session. Pending gate cards are tethered directly
// beneath their matching tool_call item; unanchored gates land at the end of
// the active turn. Optimistic rows and <ActiveStreamingTurn /> sit at the tail.
import { useMemo, type ReactNode } from "react";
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
import { VirtualRows } from "./VirtualRows";
import {
  dismissOptimisticMessage,
  retryOptimisticMessage,
  useCompletedItems,
  useOptimisticMessages,
  useSessionIds,
  type OptimisticMessage,
  type TranscriptItem,
} from "./session-store";

type Row =
  | { kind: "load-earlier" }
  | { kind: "item"; item: TranscriptItem }
  | { kind: "gate"; gate: GateInfo }
  | { kind: "optimistic"; clientId: string }
  | { kind: "streaming" };

// The identity of one gate: its own id when the park minted one, else its
// wake key. A provider may repeat one tool_call_id across the gates of a
// fan-out, so the call id is NOT an identity; two gates of one call id are
// two rows, each keyed on its own gate.
export function gateIdentity(gate: GateInfo): string {
  return gate.gate_id ?? gate.event_key ?? `tcid:${gate.tool_call_id}`;
}

// Keys for one list of gate rows: an identity and which of that identity, so
// two rows without ids stay two and answering one never remounts the other.
export function gateKeys(): (gate: GateInfo, scope?: string) => string {
  const seen = new Map<string, number>();
  return (gate, scope = "") => {
    const identity = `${scope}${gateIdentity(gate)}`;
    const n = seen.get(identity) ?? 0;
    seen.set(identity, n + 1);
    return `gate:${identity}:${n}`;
  };
}

// The stable key of one non-gate row. The gate-row keys carry an occurrence
// suffix computed once per list (two gates can share one identity when the
// park minted no gate ids and the provider repeated a call id), so the
// occurrence lives with the list builder, not here.
export function rowKey(
  row: Exclude<Row, { kind: "gate" }>,
  index: number,
): string {
  switch (row.kind) {
    case "load-earlier":
      return "row:load-earlier";
    case "item":
      if (row.item.kind === "tool") return `item:tool:${row.item.item.seq}`;
      if ("seq" in row.item) return `item:${row.item.kind}:${row.item.seq}`;
      return `item:legacy:${index}`;
    case "optimistic":
      return `optimistic:${row.clientId}`;
    case "streaming":
      return "row:streaming";
    default:
      return "row:unknown";
  }
}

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

  const { rows, keys } = useMemo(() => {
    const out: Row[] = [];
    if (hasOlder) out.push({ kind: "load-earlier" });
    // Anchoring is per GATE identity, not per tool_call_id: every gate tethers
    // to its own call's tool row (or lands unanchored at the tail).
    const anchored = new Set<string>();
    for (const item of completedItems) {
      out.push({ kind: "item", item });
      if (item.kind === "tool") {
        const here = gates.filter(
          (g) =>
            g.kind === "approval" &&
            g.tool_call_id === item.item.id &&
            !anchored.has(gateIdentity(g)),
        );
        for (const gate of here) {
          out.push({ kind: "gate", gate });
          anchored.add(gateIdentity(gate));
        }
      }
    }
    // Unanchored gates land at the end of the active turn (before optimistic
    // rows and the streaming turn).
    for (const gate of gates) {
      if (!anchored.has(gateIdentity(gate))) out.push({ kind: "gate", gate });
    }
    for (const msg of optimisticMessages)
      out.push({ kind: "optimistic", clientId: msg.clientId });
    out.push({ kind: "streaming" });
    const gateKey = gateKeys();
    const rowKeys = out.map((row, index) =>
      row.kind === "gate" ? gateKey(row.gate) : rowKey(row, index),
    );
    return { rows: out, keys: rowKeys };
  }, [completedItems, gates, optimisticMessages, hasOlder]);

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
        return msg == null ? null : <OptimisticRow message={msg} />;
      }
      case "streaming":
        return <ActiveStreamingTurn canDecide={canDecide} />;
      default:
        return null;
    }
  };

  return (
    <VirtualRows
      keys={keys}
      renderRow={(index) => {
        const row = rows[index];
        return row == null ? null : renderRow(row);
      }}
      testId="transcript-scroll"
    />
  );
}

// A message of the person that the server has not confirmed yet.
export function OptimisticRow({ message }: { message: OptimisticMessage }) {
  const ids = useSessionIds();
  const act = (how: typeof retryOptimisticMessage) => () => {
    if (ids != null) how(ids.wid, ids.sid, message.clientId);
  };
  return (
    <UserTurnRow
      text={message.text}
      attachments={message.attachments}
      createdAt={message.createdAt}
      optimistic={message}
      onRetry={act(retryOptimisticMessage)}
      onDismiss={act(dismissOptimisticMessage)}
    />
  );
}

// Render one durable transcript item.
export function ItemRow({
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
