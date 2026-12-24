// Bulletproof inline approval + question gate. Tethered to its triggering tool
// call (a subtle 2px attention rail + calm elevated card) and driven by a
// STRICT finite state machine: mode is always one of idle | reject_feedback |
// submitting | resolved.
//
// The stuck-dialog fix: while "Reject with feedback" is open (mode ===
// "reject_feedback"), Approve REMAINS ENABLED and immediately cancels feedback
// mode to submit the approval. Cancel returns cleanly to idle. Submitting is
// guarded by a busy ref + state (no double-clicks), and a 200 OR a 409
// approval_stale transitions straight to "resolved" - a calm one-line status -
// then invalidates pending yields + session gates.
import { useRef, useState } from "react";
import { HelpCircle, ShieldCheck } from "lucide-react";
import { Button, Textarea } from "@/components/ui";
import { ApiError, apiPost } from "@/api/client";
import { cn } from "@/lib/cn";

export interface ApprovalGateInfo {
  kind: "approval";
  tool_call_id: string;
  gate_id?: string | null;
  // The wake key of THIS gate, for parks whose gate_id is still null.
  event_key?: string | null;
  tool_name: string;
  arguments?: unknown;
}

// One option of a choices question, as the server sends it. The label is what
// goes back in the answer; the description is shown as a muted second line.
export interface AskChoice {
  label: string;
  description?: string | null;
}

export interface AskGateInfo {
  kind: "ask";
  tool_call_id: string;
  gate_id?: string | null;
  // The wake key of THIS gate, for parks whose gate_id is still null.
  event_key?: string | null;
  prompt: string;
  choices?: AskChoice[] | null;
  multiple?: boolean;
  allow_other?: boolean;
}

export type GateInfo = ApprovalGateInfo | AskGateInfo;

type Mode = "idle" | "reject_feedback" | "submitting" | "resolved";

// A decision for a gate that has MOVED ON: 409 approval_stale (the id is
// pending under another gate), 409 already_decided (somebody else answered
// first) or 404 gate_not_pending (the id is pending under no gate of its
// kind). All resolve to the calm "Already resolved" line.
function isMovedOnGate(err: unknown): boolean {
  if (err instanceof ApiError) {
    if (err.status === 409 && err.code === "approval_stale") return true;
    if (err.status === 409 && err.code === "already_decided") return true;
    if (err.status === 404 && err.code === "gate_not_pending") return true;
  }
  return false;
}

function argsPreview(args: unknown): string {
  if (args == null) return "";
  if (typeof args === "string") return args;
  if (typeof args === "object") {
    const text = JSON.stringify(args);
    return text.length > 60 ? `${text.slice(0, 57)}...` : text;
  }
  return String(args);
}

export interface GateCardProps {
  gate: GateInfo;
  // The SESSION id the respond routes take (the gate's tool_call_id is only
  // a body field, never the path).
  sessionId: string;
  canDecide: boolean;
  onResolved: () => void;
}

export function GateCard({
  gate,
  sessionId,
  canDecide,
  onResolved,
}: GateCardProps) {
  const [mode, setMode] = useState<Mode>("idle");
  const [feedback, setFeedback] = useState("");
  const [answer, setAnswer] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  // True when the last failure came from the reason box: the card stays in
  // reject_feedback with the typed reason instead of dropping back to idle.
  const [stayInFeedback, setStayInFeedback] = useState(false);
  const [resolvedLabel, setResolvedLabel] = useState<string>("");
  const [error, setError] = useState<string | null>(null);
  // A synchronous guard against double-clicks (state updates are async).
  const busyRef = useRef(false);

  // ---- approval gate -------------------------------------------------------

  const submitApproval = async (
    decision: "approved" | "rejected",
    reason: string,
  ): Promise<void> => {
    if (busyRef.current) return;
    busyRef.current = true;
    setMode("submitting");
    setError(null);
    // A rejection sent from the reason box keeps the box open on failure,
    // with the typed reason, so a plain retry does not send it with none.
    const fromFeedback = decision === "rejected" && stayInFeedback;
    try {
      await apiPost(
        `/sessions/${encodeURIComponent(sessionId)}/tool_approval/respond`,
        {
          tool_call_id: gate.tool_call_id,
          decision,
          reason: decision === "rejected" ? reason : undefined,
          gate_id: gate.gate_id ?? undefined,
        },
      );
      setResolvedLabel(decision === "approved" ? "Approved" : "Rejected");
      setMode("resolved");
      onResolved();
    } catch (err) {
      if (isMovedOnGate(err)) {
        setResolvedLabel("Already resolved");
        setMode("resolved");
        onResolved();
      } else {
        setMode(fromFeedback ? "reject_feedback" : "idle");
        setError(
          err instanceof ApiError
            ? (err.detail ?? err.message)
            : "Could not send the decision",
        );
      }
    } finally {
      busyRef.current = false;
    }
  };

  // ---- question gate -------------------------------------------------------

  // A choice-only answer (no free text) is a valid submission: the guard
  // requires a selection OR typed text, never both. The choices shape the
  // backend validates is {choices: [...], other: <text> | null}.
  const hasChoices = gate.kind === "ask" && (gate.choices?.length ?? 0) > 0;
  const hasTypedText = answer.trim() !== "";
  // With choices and allow_other false the server takes no write-your-own
  // answer, so the text box is not shown and typed text cannot be sent.
  const showTextBox = !hasChoices || (gate.allow_other ?? true);
  const canSubmitAnswer = hasChoices
    ? selected.length > 0 || (showTextBox && hasTypedText)
    : hasTypedText;

  const submitAnswer = async (): Promise<void> => {
    if (busyRef.current || !canSubmitAnswer) return;
    busyRef.current = true;
    setMode("submitting");
    setError(null);
    // A single-answer question (multiple false) takes ONE thing, a label or a
    // typed text: the card keeps the two mutually exclusive (picking a choice
    // clears the text, typing clears the pick), so exactly one is set and the
    // server never sees a pick and text together, which it refuses.
    const response = hasChoices
      ? { choices: selected, other: hasTypedText ? answer.trim() : null }
      : answer.trim();
    try {
      await apiPost(
        `/sessions/${encodeURIComponent(sessionId)}/ask_user/respond`,
        {
          tool_call_id: gate.tool_call_id,
          response,
          gate_id: gate.gate_id ?? undefined,
        },
      );
      setResolvedLabel("Answered");
      setMode("resolved");
      onResolved();
    } catch (err) {
      if (isMovedOnGate(err)) {
        setResolvedLabel("Already resolved");
        setMode("resolved");
        onResolved();
      } else {
        setMode("idle");
        setError(
          err instanceof ApiError
            ? (err.detail ?? err.message)
            : "Could not send the answer",
        );
      }
    } finally {
      busyRef.current = false;
    }
  };

  // ---- resolved: a calm one-line status ------------------------------------

  if (mode === "resolved") {
    return (
      <div
        className="my-2 flex items-center gap-2 rounded-md border border-border-subtle bg-bg-1 px-3 py-2 text-[13px] text-text-secondary"
        data-testid="gate-resolved"
      >
        <ShieldCheck aria-hidden="true" size={14} className="text-success" />
        <span>{resolvedLabel}</span>
      </div>
    );
  }

  // ---- no permission: explain honestly, no dead buttons --------------------

  if (!canDecide) {
    return (
      <div className="my-2 rounded-md border-l-2 border-attention bg-bg-1 px-3 py-2">
        <p className="text-[13px] font-medium text-text">
          {gate.kind === "approval"
            ? "Needs your approval"
            : "Question from agent"}
        </p>
        <p className="mt-1 text-[13px] text-text-secondary">
          You need full access to this workspace to answer it. Ask a teammate
          with full access, or an admin, to decide.
        </p>
      </div>
    );
  }

  const submitting = mode === "submitting";

  // ---- question gate rendering --------------------------------------------

  if (gate.kind === "ask") {
    const choices = Array.isArray(gate.choices) ? gate.choices : [];
    const pick = (label: string): void => {
      setSelected((prev) => {
        if (!gate.multiple) return prev.includes(label) ? [] : [label];
        return prev.includes(label)
          ? prev.filter((c) => c !== label)
          : [...prev, label];
      });
      // A single-answer question takes one thing only: picking a choice
      // replaces the one before and clears the text, and typing clears the
      // choice (the other way round), so the two never ride together.
      if (!gate.multiple) setAnswer("");
    };
    return (
      <div
        className="my-2 rounded-md border-l-2 border-attention bg-bg-elev px-3 py-3"
        data-testid="gate-card"
      >
        <div className="flex items-center gap-2">
          <HelpCircle aria-hidden="true" size={15} className="text-attention" />
          <p className="text-[13px] font-medium text-text">
            Question from agent
          </p>
        </div>
        <p className="mt-2 text-[14px] text-text">{gate.prompt}</p>
        {choices.length > 0 ? (
          <div className="mt-2 flex flex-wrap gap-2">
            {choices.map((choice) => {
              const isOn = selected.includes(choice.label);
              return (
                <button
                  key={choice.label}
                  type="button"
                  aria-pressed={isOn}
                  onClick={() => pick(choice.label)}
                  className={cn(
                    "min-h-[44px] rounded-md border px-3 py-1.5 text-[13px] sm:min-h-0",
                    isOn
                      ? "border-accent-border bg-accent-dim text-accent"
                      : "border-border-control bg-bg-2 text-text hover:bg-bg-hover",
                  )}
                >
                  {choice.label}
                  {choice.description != null && choice.description !== "" ? (
                    <span className="mt-0.5 block text-[12px] text-text-muted">
                      {choice.description}
                    </span>
                  ) : null}
                </button>
              );
            })}
          </div>
        ) : null}
        {showTextBox ? (
          <Textarea
            aria-label="Your answer"
            value={answer}
            onChange={(e) => {
              setAnswer(e.target.value);
              // Typing a text answer on a single-answer question clears the
              // picked choice: the server takes one answer only.
              if (!gate.multiple) setSelected([]);
            }}
            placeholder="Type your answer"
            className="mt-2"
            rows={2}
          />
        ) : null}
        {error != null ? (
          <p className="mt-1 text-[13px] text-danger">{error}</p>
        ) : null}
        <div className="mt-2 flex justify-end">
          <Button
            variant="primary"
            size="sm"
            busy={submitting}
            blocked={!canSubmitAnswer}
            onClick={() => void submitAnswer()}
          >
            Send answer
          </Button>
        </div>
      </div>
    );
  }

  // ---- approval gate rendering --------------------------------------------

  const preview = argsPreview(gate.arguments);
  return (
    <div
      className="my-2 rounded-md border-l-2 border-attention bg-bg-elev px-3 py-3"
      data-testid="gate-card"
    >
      <p className="text-[13px] font-medium text-text">Needs your approval</p>
      <p className="mt-1 text-[14px] text-text">
        <span className="font-mono text-[13px]">{gate.tool_name}</span>
        {preview !== "" ? (
          <span className="ml-2 font-mono text-xs text-text-muted">
            {preview}
          </span>
        ) : null}
      </p>

      {mode === "reject_feedback" ? (
        <Textarea
          aria-label="Reason for rejecting"
          value={feedback}
          onChange={(e) => setFeedback(e.target.value)}
          placeholder="Why should this not run? (optional)"
          className="mt-2"
          rows={2}
        />
      ) : null}

      {error != null ? (
        <p className="mt-1 text-[13px] text-danger">{error}</p>
      ) : null}

      <div className="mt-2 flex flex-wrap items-center justify-end gap-2">
        {mode === "reject_feedback" ? (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setMode("idle");
              setStayInFeedback(false);
            }}
          >
            Cancel
          </Button>
        ) : (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setStayInFeedback(true);
              setMode("reject_feedback");
            }}
            data-testid="reject-feedback-toggle"
          >
            Reject with feedback
          </Button>
        )}
        <Button
          variant="secondary"
          size="sm"
          busy={submitting}
          onClick={() =>
            void submitApproval(
              "rejected",
              mode === "reject_feedback" ? feedback : "",
            )
          }
        >
          Reject
        </Button>
        {/* Approve stays enabled even in reject_feedback: clicking it cancels
            feedback mode and submits the approval (the stuck-dialog fix). */}
        <Button
          variant="primary"
          size="sm"
          busy={submitting}
          onClick={() => {
            setStayInFeedback(false);
            void submitApproval("approved", "");
          }}
          data-testid="approve-button"
        >
          Approve
        </Button>
      </div>
    </div>
  );
}
