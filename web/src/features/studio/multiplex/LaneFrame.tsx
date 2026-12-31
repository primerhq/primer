// The frame around every row of a Multiplexed Chat. It says whose row it is
// three ways: the session's name and short id, its shade and edge, and how far
// it is indented. The rows inside are the ones of the session's own chat.
import { useMemo, type CSSProperties, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useToastStore } from "@/components/ui";
import { cn } from "@/lib/cn";
import { AnswerBoxContext } from "../session/answer-parts/contexts";
import { SessionContext } from "../session/session-store";
import type { Lane } from "./lanes";

// A child of a child of a child still leaves room for its text on a phone.
const MAX_INDENT = 4;

export function laneColours(tone: number | null): CSSProperties {
  return {
    "--lane": tone === null ? "var(--border-strong)" : `var(--lane-${tone})`,
    "--lane-tint": tone === null ? "var(--bg-1)" : `var(--lane-${tone}-tint)`,
  } as CSSProperties;
}

export function LaneDot({ live = false }: { live?: boolean }) {
  return (
    <span
      aria-hidden="true"
      className="h-2 w-2 shrink-0 rounded-full bg-[var(--lane)]"
      style={
        live
          ? { animation: "primer-live-rail 1.4s ease-in-out infinite" }
          : undefined
      }
    />
  );
}

export interface LaneFrameProps {
  lane: Lane;
  /** Another session is picked out in the bar at the top. */
  dimmed: boolean;
  /** The message was sent to this session and is not from it. */
  to?: boolean;
  /** The session is writing now: its live mark takes the session's colour. */
  live?: boolean;
  time?: string;
  children: ReactNode;
}

export function LaneFrame({
  lane,
  dimmed,
  to = false,
  live = false,
  time,
  children,
}: LaneFrameProps) {
  const pushToast = useToastStore((s) => s.push);
  const { wid, sid } = lane;
  const ids = useMemo(() => ({ wid, sid }), [wid, sid]);

  const copyId = (): void => {
    void navigator.clipboard?.writeText(sid).then(
      () => pushToast({ tone: "success", message: "Session ID copied" }),
      () => pushToast({ tone: "error", message: "Could not copy" }),
    );
  };

  return (
    <SessionContext.Provider value={ids}>
      <article
        aria-label={to ? `To ${lane.name}` : lane.name}
        data-testid="lane-row"
        data-session={sid}
        className={cn(
          "my-1 rounded-r-md border-l-[3px] border-[var(--lane)] bg-[var(--lane-tint)] px-3 py-2 transition-opacity duration-150",
          // The shade makes a row's own margin show as an empty band.
          "[&>.group]:-mb-2 [&>.group]:mt-1",
          dimmed && "opacity-35",
        )}
        style={{
          ...laneColours(lane.tone),
          ...(live ? { "--accent": "var(--lane)" } : null),
          marginLeft: `${Math.min(lane.depth, MAX_INDENT) * 0.875}rem`,
        }}
      >
        <header className="flex min-w-0 items-center gap-2 text-[12px]">
          <LaneDot live={live} />
          {to ? <span className="shrink-0 text-text-muted">To</span> : null}
          <Link
            to={`/studio/w/${encodeURIComponent(wid)}/s/${encodeURIComponent(sid)}`}
            title={`Open ${lane.name}`}
            className="min-w-0 truncate font-semibold text-text hover:underline"
          >
            {lane.name}
          </Link>
          <button
            type="button"
            title={`${sid} (press to copy)`}
            aria-label={`Copy session ID ${sid}`}
            data-compact-chip
            onClick={copyId}
            className="shrink-0 rounded px-1 font-mono text-text-muted hover:bg-bg-hover hover:text-text"
          >
            {lane.shortId}
          </button>
          {time ? (
            <span className="tabular ml-auto shrink-0 text-text-muted">
              {time}
            </span>
          ) : null}
        </header>
        {lane.depth === 0 ? (
          children
        ) : (
          // The box sends to the top session: a child's replies are only words.
          <AnswerBoxContext.Provider value="">
            {children}
          </AnswerBoxContext.Provider>
        )}
      </article>
    </SessionContext.Provider>
  );
}
