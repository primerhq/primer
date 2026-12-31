// The rows of a Multiplexed Chat, each inside the frame of its session.
import { useState } from "react";
import { ChevronRight } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { queryKeys } from "@/api/query-client";
import { cn } from "@/lib/cn";
import { useCanWrite } from "../use-can-write";
import { GateCard } from "../session/GateCard";
import { linkText } from "../session/links";
import { ItemRow } from "../session/TranscriptList";
import {
  getSessionStore,
  useSessionStoreState,
  type TranscriptItem,
} from "../session/session-store";
import { ActiveStreamingTurn, useTurnIsLive } from "../session/TurnRows";
import { LaneFrame } from "./LaneFrame";
import type { Lane } from "./lanes";
import { workText, type MergedRow } from "./merge";
import type { LaneGate } from "./use-tree-sessions";

function clock(at: string): string {
  const ms = Date.parse(at);
  return Number.isFinite(ms)
    ? new Date(ms).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      })
    : "";
}

// What a child was asked to do: three lines of it, the rest on a press.
function Brief({ text, files }: { text: string; files: number }) {
  const [open, setOpen] = useState(false);
  const long = text.length > 240 || text.split("\n").length > 3;
  return (
    <div className="mt-1 text-[13px] text-text-secondary">
      <p
        className={cn(
          "whitespace-pre-wrap break-words",
          long && !open && "line-clamp-3",
        )}
      >
        {linkText(text)}
      </p>
      {long ? (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((was) => !was)}
          className="mt-1 text-[12px] text-text-muted underline underline-offset-2 hover:text-text"
        >
          {open ? "Show less" : "Show all"}
        </button>
      ) : null}
      {files > 0 ? (
        <p className="mt-1 text-[12px] text-text-muted">
          {files === 1 ? "1 file attached" : `${files} files attached`}
        </p>
      ) : null}
    </div>
  );
}

function Work({ items }: { items: TranscriptItem[] }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((was) => !was)}
        className="mt-1 flex items-center gap-1.5 text-[13px] text-text-muted hover:text-text"
      >
        <ChevronRight
          aria-hidden="true"
          size={13}
          className={cn(
            "transition-transform duration-150",
            open && "rotate-90",
          )}
        />
        {workText(items)}
      </button>
      {open
        ? items.map((item, i) => (
            <ItemRow
              key={item.kind === "tool" ? item.item.seq : `text-${i}`}
              item={item}
            />
          ))
        : null}
    </>
  );
}

export function LaneRow({ row, dimmed }: { row: MergedRow; dimmed: boolean }) {
  const { lane } = row;
  if (row.kind === "work") {
    const first = row.items[0];
    return (
      <LaneFrame
        lane={lane}
        dimmed={dimmed}
        time={first?.kind === "tool" ? clock(first.item.startedAt) : undefined}
      >
        <Work items={row.items} />
      </LaneFrame>
    );
  }
  const { item } = row;
  const sent =
    item.kind === "user" || (item.kind === "legacy" && item.role === "user");
  // A message of the person, and a tool call, say their own time.
  const time = item.kind === "assistant" ? clock(item.createdAt) : undefined;
  if (item.kind === "user" && lane.depth > 0) {
    return (
      <LaneFrame lane={lane} dimmed={dimmed} to time={clock(item.createdAt)}>
        <Brief text={item.text} files={item.attachments.length} />
      </LaneFrame>
    );
  }
  return (
    <LaneFrame lane={lane} dimmed={dimmed} to={sent} time={time}>
      <ItemRow item={item} />
    </LaneFrame>
  );
}

export function LaneGateRow({
  lane,
  gate,
  dimmed,
}: LaneGate & {
  dimmed: boolean;
}) {
  const canDecide = useCanWrite(lane.wid);
  const queryClient = useQueryClient();
  const refresh = (): void => {
    for (const queryKey of [
      queryKeys.sessionGates(lane.wid, lane.sid),
      queryKeys.session(lane.sid),
    ]) {
      void queryClient.invalidateQueries({ queryKey });
    }
  };
  return (
    <LaneFrame lane={lane} dimmed={dimmed}>
      <GateCard
        gate={gate}
        sessionId={lane.sid}
        canDecide={canDecide}
        onResolved={refresh}
      />
    </LaneFrame>
  );
}

// What one session is writing right now; nothing while it is not.
export function LiveLane({ lane, dimmed }: { lane: Lane; dimmed: boolean }) {
  const canDecide = useCanWrite(lane.wid);
  const store = getSessionStore(lane.wid, lane.sid);
  const live = useTurnIsLive(store);
  const streaming = useSessionStoreState(store, (s) => s.liveParts.length > 0);
  if (!live && !streaming) return null;
  return (
    <LaneFrame lane={lane} dimmed={dimmed} live>
      <ActiveStreamingTurn canDecide={canDecide} />
    </LaneFrame>
  );
}
