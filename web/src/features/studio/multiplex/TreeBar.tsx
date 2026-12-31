import { Check } from "lucide-react";
import type { SessionDescendants } from "@/api/types";
import { cn } from "@/lib/cn";
import { countsText, olderText } from "../session-tree";
import { LaneDot, laneColours } from "./LaneFrame";
import type { Lane } from "./lanes";

// The top of a Multiplexed Chat: every session with its colour and its state.
// A press picks one out and dims the rest.
export function TreeBar({
  lanes,
  tree,
  treeFailed,
  leftOut,
  picked,
  onPick,
}: {
  lanes: Lane[];
  tree: SessionDescendants | undefined;
  treeFailed: boolean;
  leftOut: number;
  picked: string | null;
  onPick: (sid: string | null) => void;
}) {
  const hidden = tree?.hidden ?? 0;
  const notes = [
    tree ? countsText(tree, "below") : "",
    treeFailed ? "Could not load the sessions below" : "",
    leftOut > 0 ? olderText(leftOut) : "",
    hidden > 0 ? `${hidden} in workspaces you cannot open` : "",
  ].filter(Boolean);
  return (
    <div className="shrink-0 border-b border-border-subtle px-4 py-2">
      <div className="flex min-w-0 flex-wrap items-baseline gap-x-3">
        <h1 className="min-w-0 truncate text-[15px] font-semibold text-text">
          {lanes[0]?.name}
        </h1>
        <p className="text-[12px] text-text-muted">{notes.join(", ")}</p>
      </div>
      <fieldset
        aria-label="Sessions in this chat"
        className="mt-2 flex max-h-24 flex-wrap gap-1.5 overflow-y-auto"
      >
        {lanes.map((lane) => (
          <button
            key={lane.sid}
            type="button"
            aria-pressed={picked === lane.sid}
            title={`${lane.name} (${lane.sid})`}
            onClick={() => onPick(picked === lane.sid ? null : lane.sid)}
            style={laneColours(lane.tone)}
            className={cn(
              "flex max-w-[260px] items-center gap-1.5 rounded-full border bg-[var(--lane-tint)] px-2.5 py-1 text-[12px] text-text-secondary hover:text-text max-sm:min-h-[44px]",
              picked === lane.sid
                ? "border-[var(--lane)]"
                : "border-border-subtle",
            )}
          >
            {/* The border colour alone does not show which is picked. */}
            {picked === lane.sid ? (
              <Check aria-hidden="true" size={12} className="shrink-0" />
            ) : null}
            <LaneDot live={lane.state === "working"} />
            <span className="min-w-0 truncate">{lane.name}</span>
            <span
              className={cn(
                "shrink-0",
                lane.state === "needs you"
                  ? "font-semibold text-attention"
                  : "text-text-muted",
              )}
            >
              {lane.state}
            </span>
          </button>
        ))}
      </fieldset>
    </div>
  );
}
