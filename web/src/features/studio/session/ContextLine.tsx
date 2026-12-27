// The line on the message box's top edge: the part of the context window in use,
// what a summary left (solid) and what came after (dashed), and the two places
// where primer acts. Icons sit a row above the labels, so the two never collide.
import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  type LucideIcon,
  Minimize2,
  Scissors,
  WandSparkles,
} from "lucide-react";
import { queryKeys } from "@/api/query-client";
import { Tooltip } from "@/components/ui";
import { cn } from "@/lib/cn";
import { contextView, type Gauge } from "./context-gauge";
import { useSessionHandle, useSessionStoreState } from "./session-store";
import type { SessionRow } from "./SessionHeader";

export function ContextLine({ session }: { session: SessionRow }) {
  const handle = useSessionHandle();
  const isGraph = session.binding?.kind === "graph";
  // No session event tells of a call that goes on to a tool, or of a summary before it, so each one reads the row
  // again. The turn's last call has its event: a read before that one could show the turn as still running.
  const lastCall = useSessionStoreState(
    handle,
    () =>
      handle.recordsBySeq
        .filter(
          (r) =>
            r.kind === "done" &&
            r.payload.stop_reason === "tool_use" &&
            !r.payload.delegated,
        )
        .at(-1)?.seq ?? null,
  );
  const queryClient = useQueryClient();
  useEffect(() => {
    if (lastCall == null || isGraph) return;
    void queryClient.invalidateQueries({
      queryKey: queryKeys.session(handle.sid),
    });
  }, [lastCall, isGraph, handle.sid, queryClient]);
  if (isGraph) return null;
  const usage = session.usage;
  const view = contextView({
    used: usage?.last_input_tokens || usage?.compacted_to_tokens || 0,
    window: session.context_length ?? null,
    soft: session.soft_compaction_at ?? null,
    hard: session.compaction_at ?? null,
    compactedTo: usage?.compacted_to_tokens ?? 0,
  });
  if (view == null) return null;
  if (view.kind === "tokens") {
    return (
      <p className="mx-4 mb-1 text-right text-[11px] tabular-nums text-text-muted">
        {view.label}
      </p>
    );
  }
  return <GaugeLine gauge={view.gauge} />;
}

function GaugeLine({ gauge }: { gauge: Gauge }) {
  const { percent, segments, seam, soft, hard } = gauge;
  const over = segments.some((s) => s.over);
  return (
    <div className="relative z-10 mx-4 -mb-px h-8" data-testid="context-line">
      {/* biome-ignore lint/a11y/useSemanticElements: a native meter cannot draw the dashed and two-colour parts */}
      <div
        role="meter"
        aria-label="Context used"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        aria-valuetext={gauge.text}
        className="absolute inset-x-0 bottom-0 h-0.5 bg-border-subtle"
      >
        {segments.map((s) => (
          <span
            key={`${s.from}-${s.to}`}
            data-dashed={s.dashed}
            data-over={s.over}
            className={cn(
              "absolute bottom-0 block",
              s.dashed ? "border-t-2 border-dashed" : "h-0.5",
              s.dashed &&
                (s.over ? "border-attention" : "border-text-secondary"),
              !s.dashed && (s.over ? "bg-attention" : "bg-text-secondary"),
            )}
            style={{ left: `${s.from}%`, width: `${s.to - s.from}%` }}
          />
        ))}
      </div>
      {gauge.used > 0 ? (
        <span
          aria-hidden="true"
          className={cn(
            "absolute bottom-1 px-1 text-[11px] leading-none tabular-nums",
            over ? "text-attention" : "text-text-secondary",
          )}
          // Near the right end it moves left of its end point, clear of the window.
          style={
            percent > 80
              ? { right: `max(${100 - percent}%, 2.75rem)` }
              : { left: `${percent}%` }
          }
        >
          {percent}%
        </span>
      ) : null}
      <span
        aria-hidden="true"
        className="absolute right-0 bottom-1 text-[11px] leading-none tabular-nums text-text-muted"
      >
        {gauge.window}
      </span>
      {seam != null ? (
        <Mark at={seam} icon={Minimize2} tip="History summarised here" info />
      ) : null}
      {soft != null ? (
        <Mark
          at={soft}
          icon={Scissors}
          tip="From here the agent is asked to tidy up its context"
        />
      ) : null}
      {hard != null ? (
        <Mark
          at={hard}
          icon={WandSparkles}
          tip="From here primer summarises the older history"
        />
      ) : null}
    </div>
  );
}

function Mark({
  at,
  icon: Icon,
  tip,
  info = false,
}: {
  at: number;
  icon: LucideIcon;
  tip: string;
  info?: boolean;
}) {
  return (
    <>
      <span
        aria-hidden="true"
        className={cn(
          "absolute -bottom-1 h-2.5 w-px",
          info ? "bg-info" : "bg-text-muted",
        )}
        style={{ left: `${at}%` }}
      />
      <Tooltip content={tip}>
        <span
          className={cn(
            "absolute bottom-[18px] -translate-x-1/2",
            info ? "text-info" : "text-text-muted",
          )}
          style={{ left: `${at}%` }}
        >
          <Icon aria-hidden="true" size={12} />
        </span>
      </Tooltip>
    </>
  );
}
