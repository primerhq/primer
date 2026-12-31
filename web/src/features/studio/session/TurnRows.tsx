// The transcript's row components. Each is React.memo-wrapped and reads only
// the slice it needs, so a streaming turn re-renders ONLY <ActiveStreamingTurn
// /> (the sole subscriber to liveParts) while completed rows stay put.
import { memo, useEffect, useMemo, useState, type ReactNode } from "react";
import { Button, useToastStore } from "@/components/ui";
import { apiPost } from "@/api/client";
import {
  Brain,
  ChevronRight,
  Copy,
  Paperclip,
  RotateCcw,
  X,
} from "lucide-react";
import { cn } from "@/lib/cn";
import { linkText } from "./links";
import { MarkdownRenderer } from "./MarkdownRenderer";
import { LiveAnswerContext } from "./answer-parts/contexts";
import { CountdownTimer, ElapsedTimer } from "./ElapsedTimer";
import { ToolCallCard } from "./ToolCallCard";
import type {
  OptimisticMessage,
  SessionStoreHandle,
  TranscriptItem,
} from "./session-store";
import {
  failureWords,
  useAgentPhase,
  useLiveParts,
  useRetryAt,
  useRetryReason,
  useSessionHandle,
  useSessionStoreState,
  useTurnActiveOptimistic,
  useTurnStartedAt,
  useTurnStatus,
} from "./session-store";

// A memoized, tabular-nums timestamp for a row.
function useTimestamp(createdAt: string): string {
  return useMemo(() => {
    const ms = Date.parse(createdAt);
    if (!Number.isFinite(ms)) return "";
    const d = new Date(ms);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }, [createdAt]);
}

// Models break lines on purpose, so an answer keeps its single line breaks.
// Files and documents are wrapped by hand, so they do not.
const ANSWER_CLASS = "whitespace-pre-line";

// ---- user row ---------------------------------------------------------------

export const UserTurnRow = memo(function UserTurnRow({
  text,
  attachments,
  createdAt,
  steered,
  optimistic,
  onRetry,
  onDismiss,
}: {
  text: string;
  attachments: Array<{ path: string }>;
  createdAt: string;
  steered?: boolean;
  optimistic?: OptimisticMessage;
  onRetry?: () => void;
  onDismiss?: () => void;
}) {
  const time = useTimestamp(createdAt);
  return (
    <div className="my-3 flex justify-end" data-testid="user-turn">
      <div className="max-w-[85%] rounded-lg bg-accent-dim px-4 py-2.5">
        <div className="prose-measure whitespace-pre-wrap text-[15px] text-text">
          {linkText(text)}
        </div>
        {attachments.length > 0 ? (
          <div className="mt-2 flex flex-wrap gap-1">
            {attachments.map((a) => (
              <span
                key={a.path}
                className="inline-flex items-center gap-1 rounded bg-bg-2 px-2 py-0.5 font-mono text-xs text-text-secondary"
              >
                <Paperclip aria-hidden="true" size={11} />
                {a.path}
              </span>
            ))}
          </div>
        ) : null}
        <div className="mt-1 flex items-center justify-end gap-2">
          {steered ? (
            <span className="text-xs text-text-muted">sent mid-turn</span>
          ) : null}
          {optimistic?.status === "sending" ? (
            <span className="text-xs text-text-muted">Sending</span>
          ) : null}
          {optimistic?.status === "failed" ? (
            <span className="flex items-center gap-2 text-xs text-danger">
              <span>{optimistic.errorMessage ?? "Could not send"}</span>
              {onRetry != null ? (
                <button
                  type="button"
                  aria-label="Retry"
                  onClick={onRetry}
                  className="rounded p-1 hover:bg-bg-hover"
                >
                  <RotateCcw aria-hidden="true" size={12} />
                </button>
              ) : null}
              {onDismiss != null ? (
                <button
                  type="button"
                  aria-label="Dismiss"
                  onClick={onDismiss}
                  className="rounded p-1 hover:bg-bg-hover"
                >
                  <X aria-hidden="true" size={12} />
                </button>
              ) : null}
            </span>
          ) : null}
          {time !== "" ? (
            <span className="tabular text-xs text-text-muted">{time}</span>
          ) : null}
        </div>
      </div>
    </div>
  );
});

// ---- assistant row ----------------------------------------------------------

export const AssistantTurnRow = memo(function AssistantTurnRow({
  text,
  onOpenTrace,
}: {
  text: string;
  onOpenTrace?: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const copy = (): void => {
    void navigator.clipboard?.writeText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };
  return (
    <div className="group my-3" data-testid="assistant-turn">
      <MarkdownRenderer source={text} className={ANSWER_CLASS} />
      {/* Hover actions revealed by CSS (no mouse handlers on a static div):
          they fade in on hover and on keyboard focus within the row. */}
      <div className="mt-1 flex gap-1 opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-within:opacity-100">
        <button
          type="button"
          aria-label="Copy message"
          data-compact-chip
          onClick={copy}
          className="rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text max-sm:min-h-[40px] max-sm:min-w-[40px]"
        >
          <Copy aria-hidden="true" size={13} />
        </button>
        {onOpenTrace != null ? (
          <button
            type="button"
            aria-label="Open turn trace"
            data-compact-chip
            onClick={onOpenTrace}
            className="rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text max-sm:min-h-[40px] max-sm:min-w-[40px]"
          >
            <Brain aria-hidden="true" size={13} />
          </button>
        ) : null}
      </div>
      {copied ? <span className="sr-only">Copied</span> : null}
    </div>
  );
});

// ---- thought block (auto-collapses once finished) ---------------------------

export const ThoughtBlock = memo(function ThoughtBlock({
  text,
  streaming,
}: {
  text: string;
  streaming?: boolean;
}) {
  // Open while the reasoning streams; collapse once it finishes (the user can
  // reopen it).
  const [open, setOpen] = useState(streaming === true);
  const [finished, setFinished] = useState(streaming !== true);
  if (streaming === false && !finished) {
    setFinished(true);
    setOpen(false);
  }
  return (
    <div className="my-2" data-testid="thought-block">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-1.5 text-[13px] text-text-muted hover:text-text-secondary"
      >
        <ChevronRight
          aria-hidden="true"
          size={13}
          className={cn(
            "transition-transform duration-150",
            open && "rotate-90",
          )}
        />
        <Brain aria-hidden="true" size={13} />
        <span>{streaming ? "Thinking" : "Thought"}</span>
      </button>
      {open ? (
        <div className="mt-1 whitespace-pre-wrap break-words pl-6 text-[13px] text-text-muted">
          {linkText(text)}
        </div>
      ) : null}
    </div>
  );
});

// ---- lifecycle divider ------------------------------------------------------

export const LifecycleDivider = memo(function LifecycleDivider({
  item,
}: {
  item: Extract<TranscriptItem, { kind: "lifecycle" }>;
}) {
  return (
    <div
      className="my-3 flex items-center gap-3"
      data-testid="lifecycle-divider"
    >
      <span className="h-px flex-1 bg-border-subtle" />
      <span className="text-center text-xs text-text-muted">
        <span className="font-medium text-text-secondary">{item.title}</span>
        {item.detail != null ? (
          <span className="ml-2">{item.detail}</span>
        ) : null}
        {item.next != null ? (
          <span className="mt-0.5 block max-w-[60ch]">{item.next}</span>
        ) : null}
      </span>
      <span className="h-px flex-1 bg-border-subtle" />
    </div>
  );
});

// ---- the retry row (shown while the turn waits to try again) ----------------

// Whether `at` has passed, as it does. Also true when there is no such time: the
// next try was asked for.
function usePassed(at: string | null): boolean {
  const left = at == null ? 0 : Date.parse(at) - Date.now();
  // A timer may fire a moment early by the clock, so it says which time passed.
  const [passed, setPassed] = useState<string | null>(null);
  useEffect(() => {
    const ms = at == null ? 0 : Date.parse(at) - Date.now();
    if (!(ms > 0)) return undefined;
    const id = setTimeout(() => setPassed(at), ms);
    return () => clearTimeout(id);
  }, [at]);
  return passed === at || !(left > 0);
}

function RetryRow({ canDecide }: { canDecide: boolean }) {
  const handle = useSessionHandle();
  const { wid, sid } = handle;
  const retryAt = useRetryAt();
  const retryReason = useRetryReason();
  const trying = usePassed(retryAt);
  const [busy, setBusy] = useState(false);
  const pushToast = useToastStore((s) => s.push);

  const words = retryReason != null ? failureWords(retryReason) : null;

  const retryNow = (): void => {
    setBusy(true);
    void apiPost(
      `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/resume?retry_only=true`,
      {},
    )
      .then(() => {
        // Unless the turn has already made that try and waits for the one after.
        if (handle.store.getState().retryAt === retryAt) {
          handle.store.setState({ retryAt: null });
        }
      })
      .catch(() => {
        pushToast({ tone: "error", message: "Could not retry now" });
      })
      .finally(() => setBusy(false));
  };

  return (
    <div
      className="mt-1 flex flex-wrap items-center gap-2 text-[13px] text-text-secondary"
      data-testid="retry-row"
    >
      {words != null ? <span>The last try failed: {words.what}.</span> : null}
      <span role="status">{trying ? "Trying now." : null}</span>
      {trying || retryAt == null ? null : (
        <>
          <span>Next try in</span>
          <CountdownTimer deadline={retryAt} active />
        </>
      )}
      {/* It stays once the time has passed: another wait of the turn, or a clock
          that is ahead of the server's, may still have a while to go. */}
      {canDecide ? (
        <Button size="sm" busy={busy || retryAt == null} onClick={retryNow}>
          Retry now
        </Button>
      ) : null}
    </div>
  );
}

// Whether a session's turn runs, or is about to.
export function useTurnIsLive(handle: SessionStoreHandle): boolean {
  return useSessionStoreState(
    handle,
    (s) =>
      s.sessionStatus !== "ended" &&
      (s.turnActiveOptimistic ||
        s.turnStatus === "running" ||
        s.turnStatus === "claimable" ||
        s.turnStatus === "arming" ||
        s.agentPhase != null),
  );
}

// ---- the ONE component subscribed to liveStream -----------------------------

// Renders the in-flight turn: a calm 2px accent live pulse hairline on the
// left edge, streaming reasoning, in-place streaming tool-call cards showing
// the real tool name + an isolated ElapsedTimer, and block-memoized streaming
// assistant prose. This is the ONLY component that reads liveParts, so 50ms
// token deltas re-render nothing else.
//
// It ALSO renders while the turn is active but nothing has streamed yet (the
// queued/arming/thinking window between Send and the first token): the calm
// status bar keeps the transcript honest during that gap. The pulse animates
// the rail + status dot ONLY; the prose text never pulses.
export function ActiveStreamingTurn({ canDecide }: { canDecide: boolean }) {
  const liveParts = useLiveParts();
  const turnStatus = useTurnStatus();
  const agentPhase = useAgentPhase();
  const turnStartedAt = useTurnStartedAt();
  const turnActiveOptimistic = useTurnActiveOptimistic();
  const isActive = useTurnIsLive(useSessionHandle());

  if (!isActive && liveParts.length === 0) return null;

  // Group consecutive text parts into a single prose block; reasoning and tool
  // parts render in place.
  const prose: string[] = [];
  const nodes: ReactNode[] = [];
  for (const part of liveParts) {
    if (part.kind === "text") {
      prose.push(part.text);
    } else {
      // Flush any accumulated prose before a non-text part.
      if (prose.length > 0) {
        nodes.push(
          <MarkdownRenderer
            key={`prose-${nodes.length}`}
            source={prose.join("")}
            className={ANSWER_CLASS}
          />,
        );
        prose.length = 0;
      }
      if (part.kind === "reasoning") {
        nodes.push(
          <ThoughtBlock key={part.partId} text={part.text} streaming />,
        );
      } else {
        nodes.push(
          <div key={part.partId} className="my-1 rounded-md bg-bg-1 px-3 py-2">
            <div className="flex items-center gap-2">
              <span className="font-mono text-[13px] font-medium text-text">
                {part.toolName ?? "tool"}
              </span>
              <ElapsedTimer
                startedAt={part.startedAt}
                active={part.state === "streaming"}
              />
            </div>
          </div>,
        );
      }
    }
  }
  if (prose.length > 0) {
    nodes.push(
      <MarkdownRenderer
        key={`prose-${nodes.length}`}
        source={prose.join("")}
        className={ANSWER_CLASS}
      />,
    );
  }

  // Plain-language status label for the calm live bar.
  const phaseLabel =
    agentPhase === "thinking"
      ? "Thinking"
      : agentPhase === "executing"
        ? "Running tool"
        : agentPhase === "responding"
          ? "Responding"
          : agentPhase === "retrying"
            ? "No answer, retrying"
            : agentPhase === "waiting"
              ? "Waiting"
              : turnActiveOptimistic ||
                  turnStatus === "arming" ||
                  turnStatus === "claimable"
                ? "Queued"
                : "Working";

  return (
    <div className="relative my-3 pl-4" data-testid="active-streaming-turn">
      {/* The pulse lives on the rail and the status dot ONLY: animating the
          prose container's opacity would dim the text itself. */}
      <span
        aria-hidden="true"
        className="absolute inset-y-0 left-0 w-0.5 rounded-full bg-accent"
        style={{ animation: "primer-live-rail 1.8s ease-in-out infinite" }}
      />
      <LiveAnswerContext.Provider value={true}>
        {nodes}
      </LiveAnswerContext.Provider>
      {isActive ? (
        <div
          className="mt-2 flex items-center gap-2"
          data-testid="turn-activity-indicator"
          role="status"
          aria-live="polite"
        >
          <span
            aria-hidden="true"
            className="h-2 w-2 shrink-0 rounded-full bg-accent"
            style={{ animation: "primer-live-rail 1.4s ease-in-out infinite" }}
          />
          <span className="text-[13px] font-medium text-text-secondary">
            {phaseLabel}...
          </span>
          {turnStartedAt != null ? (
            <ElapsedTimer startedAt={turnStartedAt} active />
          ) : null}
        </div>
      ) : null}
      {isActive && agentPhase === "retrying" ? (
        <RetryRow canDecide={canDecide} />
      ) : null}
    </div>
  );
}

// Render a completed tool item (delegated so TranscriptList stays lean).
export function CompletedToolRow({
  item,
}: {
  item: Extract<TranscriptItem, { kind: "tool" }>["item"];
}) {
  return <ToolCallCard item={item} />;
}
