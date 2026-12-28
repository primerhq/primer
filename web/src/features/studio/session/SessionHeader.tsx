// The session header: two elements.
//  1. An inline click-to-rename title (semantic button -> input, Enter saves,
//     Escape cancels; read-only workspaces cannot rename).
//  2. Controls: a Trace drawer toggle and an overflow menu (Pause session,
//     Compact history, End session, Open audit, Copy session ID, Delete).
import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  MoreHorizontal,
  Palette,
  Pencil,
  Workflow,
} from "lucide-react";
import {
  Button,
  DropdownMenu,
  DropdownMenuItem,
  useToastStore,
} from "@/components/ui";
import { apiPatch, apiPost, ApiError, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { WorkspaceSession } from "@/api/types";
import { DeleteSessionDialog } from "./DeleteSessionDialog";

// The session-detail row shape the view reads: the extras ride on SessionDetail.
export interface SessionRow extends WorkspaceSession {
  usage?: {
    last_input_tokens?: number;
    compacted_to_tokens?: number;
  } | null;
  context_length?: number | null;
  soft_compaction_at?: number | null;
  compaction_at?: number | null;
  model_profile_id?: string | null;
}

export interface SessionHeaderProps {
  session: SessionRow;
  wid: string;
  sid: string;
  canWrite: boolean;
  traceOpen: boolean;
  onTraceToggle: () => void;
}

export function SessionHeader({
  session,
  wid,
  sid,
  canWrite,
  traceOpen,
  onTraceToggle,
}: SessionHeaderProps) {
  const pushToast = useToastStore((s) => s.push);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const location = useLocation();
  const [deleting, setDeleting] = useState(false);

  // ---- inline rename -------------------------------------------------------
  const [renaming, setRenaming] = useState(false);
  const [draft, setDraft] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (renaming && inputRef.current != null) inputRef.current.focus();
  }, [renaming]);

  const startRename = (): void => {
    if (!canWrite) return;
    setDraft(session.name ?? "");
    setRenaming(true);
  };

  const saveRename = async (): Promise<void> => {
    const name = draft.trim();
    setRenaming(false);
    if (name === (session.name ?? "")) return;
    try {
      await apiPatch(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}`,
        {
          name: name === "" ? null : name,
        },
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.session(sid) });
    } catch (err) {
      pushToast({
        tone: "error",
        message: readRefusal(err, "Could not rename").message,
      });
    }
  };

  // ---- overflow menu actions ----------------------------------------------
  const act = async (
    fn: () => Promise<unknown>,
    okMsg: string,
  ): Promise<void> => {
    try {
      await fn();
      pushToast({ tone: "success", message: okMsg });
    } catch (err) {
      const refusal = readRefusal(err, "That did not work");
      const is409 = err instanceof ApiError && err.status === 409;
      // A compact refusal (an open turn) is a toast, never a modal.
      pushToast({ tone: is409 ? "info" : "error", message: refusal.message });
    }
  };

  const isGraph = session.binding?.kind === "graph";
  const title = session.name ?? sid;

  return (
    <header
      className="flex h-[48px] shrink-0 items-center gap-1.5 border-b border-border-subtle px-2 sm:h-12 sm:gap-2 sm:px-4"
      data-testid="session-header"
    >
      {/* 1. Inline rename */}
      {renaming ? (
        <input
          ref={inputRef}
          value={draft}
          aria-label="Session name"
          onChange={(e) => setDraft(e.target.value)}
          onBlur={() => void saveRename()}
          onKeyDown={(e) => {
            if (e.key === "Enter") void saveRename();
            if (e.key === "Escape") setRenaming(false);
          }}
          className="rounded border border-border-control bg-bg-2 px-2 py-1 text-[14px] text-text"
          data-testid="rename-input"
        />
      ) : (
        <button
          type="button"
          onClick={startRename}
          className="group flex min-w-0 max-sm:min-h-[44px] max-sm:max-w-[32vw] items-center gap-1.5 truncate text-[15px] font-medium text-text"
          data-testid="session-title"
        >
          {/* The sr-only label keeps the accessible name describing the
              action; the visible title rides inside it, so axe's
              label-content-name rule is satisfied. */}
          <span className="sr-only">
            {canWrite ? "Rename session" : "Session name"}
          </span>
          <span className="truncate">{title}</span>
          {canWrite ? (
            <Pencil
              aria-hidden="true"
              size={12}
              className="shrink-0 text-text-muted opacity-0 group-hover:opacity-100"
            />
          ) : null}
        </button>
      )}

      <span className="flex-1" />

      {/* 2. Controls */}
      <Button
        variant={
          location.pathname.includes(`/canvas/${encodeURIComponent(sid)}`)
            ? "primary"
            : "ghost"
        }
        size="icon"
        aria-label="Open canvas"
        aria-pressed={location.pathname.includes(
          `/canvas/${encodeURIComponent(sid)}`,
        )}
        className="max-sm:hidden"
        onClick={() =>
          navigate(
            `/studio/w/${encodeURIComponent(wid)}/canvas/${encodeURIComponent(sid)}`,
          )
        }
        data-testid="canvas-toggle"
      >
        <Palette aria-hidden="true" size={16} />
      </Button>
      {isGraph ? (
        <Button
          variant={
            location.pathname.includes(`/graph/${encodeURIComponent(sid)}`)
              ? "primary"
              : "ghost"
          }
          size="icon"
          aria-label="Open graph"
          aria-pressed={location.pathname.includes(
            `/graph/${encodeURIComponent(sid)}`,
          )}
          className="max-sm:hidden"
          onClick={() =>
            navigate(
              `/studio/w/${encodeURIComponent(wid)}/graph/${encodeURIComponent(sid)}`,
            )
          }
          data-testid="graph-toggle"
        >
          <Workflow aria-hidden="true" size={16} />
        </Button>
      ) : null}
      <Button
        variant={traceOpen ? "primary" : "ghost"}
        size="icon"
        aria-label="Toggle trace"
        aria-pressed={traceOpen}
        onClick={onTraceToggle}
        data-testid="trace-toggle"
      >
        <Activity aria-hidden="true" size={16} />
      </Button>

      <DropdownMenu
        trigger={
          <button
            type="button"
            aria-label="More session actions"
            className="flex items-center justify-center rounded p-1.5 text-text-muted hover:bg-bg-hover hover:text-text max-sm:min-h-[44px] max-sm:min-w-[44px]"
            data-testid="overflow-menu"
          >
            <MoreHorizontal aria-hidden="true" size={16} />
          </button>
        }
      >
        <DropdownMenuItem
          onSelect={() =>
            navigate(
              `/studio/w/${encodeURIComponent(wid)}/canvas/${encodeURIComponent(sid)}`,
            )
          }
        >
          Open canvas
        </DropdownMenuItem>
        {isGraph ? (
          <DropdownMenuItem
            onSelect={() =>
              navigate(
                `/studio/w/${encodeURIComponent(wid)}/graph/${encodeURIComponent(sid)}`,
              )
            }
          >
            Open graph
          </DropdownMenuItem>
        ) : null}
        <DropdownMenuItem
          onSelect={() =>
            void act(
              () =>
                apiPost(
                  `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/pause`,
                  {},
                ),
              "Session paused",
            )
          }
        >
          Pause session
        </DropdownMenuItem>
        <DropdownMenuItem
          onSelect={() =>
            void act(async () => {
              await apiPost(
                `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/compact`,
                {},
              );
              // No session event follows a compaction; read the row again.
              await queryClient.invalidateQueries({
                queryKey: queryKeys.session(sid),
              });
            }, "History compacted")
          }
        >
          Compact history
        </DropdownMenuItem>
        <DropdownMenuItem
          onSelect={() =>
            void act(
              () =>
                apiPost(
                  `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/cancel`,
                  {},
                ),
              "Session ended",
            )
          }
        >
          End session
        </DropdownMenuItem>
        <DropdownMenuItem
          onSelect={() =>
            navigate(
              `/studio/w/${encodeURIComponent(wid)}/audit/${encodeURIComponent(sid)}`,
            )
          }
        >
          Open audit
        </DropdownMenuItem>
        <DropdownMenuItem
          onSelect={() => {
            void navigator.clipboard?.writeText(sid);
            pushToast({ tone: "success", message: "Session ID copied" });
          }}
        >
          Copy session ID
        </DropdownMenuItem>
        {canWrite ? (
          <DropdownMenuItem danger onSelect={() => setDeleting(true)}>
            Delete session
          </DropdownMenuItem>
        ) : null}
      </DropdownMenu>
      {deleting ? (
        <DeleteSessionDialog
          wid={wid}
          sid={sid}
          name={title}
          onClose={() => setDeleting(false)}
        />
      ) : null}
    </header>
  );
}
