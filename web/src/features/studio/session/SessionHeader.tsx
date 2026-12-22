// The session header: four elements.
//  1. An inline click-to-rename title (semantic button -> input, Enter saves,
//     Escape cancels; read-only workspaces cannot rename).
//  2. An agent / model popover with an explicit Cancel button, a Close X,
//     Escape dismiss and outside-click dismiss (the P0 unclosable-dialog fix).
//     It never mutates the session until Apply is pressed.
//  3. A context-usage pill (tabular-nums) with a Tooltip breakdown.
//  4. Controls: a Trace drawer toggle and an overflow menu (Pause session,
//     Compact history, End session, Open audit, Copy session ID).
import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  MoreHorizontal,
  Palette,
  Pencil,
  Workflow,
  X,
} from "lucide-react";
import {
  Badge,
  Button,
  DropdownMenu,
  DropdownMenuItem,
  Popover,
  Tooltip,
  useToastStore,
} from "@/components/ui";
import { apiGet, apiPatch, apiPost, ApiError, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { useAuth } from "@/features/auth/useAuth";
import type { CatalogRow, WorkspaceSession } from "@/api/types";

// The session-detail row shape the header reads (usage + context_length ride
// on SessionDetail).
export interface SessionRow extends WorkspaceSession {
  usage?: {
    total_input_tokens?: number;
    total_output_tokens?: number;
    last_input_tokens?: number;
    last_output_tokens?: number;
  } | null;
  context_length?: number | null;
}

// The context-usage label + percentage (port of the legacy NV_usageOf).
function usageOf(session: SessionRow): { pct: number; label: string } {
  const u = session.usage;
  if (u == null || !u.total_input_tokens) return { pct: 0, label: "" };
  const ctx = session.context_length ?? 0;
  const used =
    (u.last_input_tokens ?? 0) > 0
      ? (u.last_input_tokens as number)
      : (u.total_input_tokens ?? 0) + (u.total_output_tokens ?? 0);
  const pct = ctx ? Math.min(100, Math.round((used / ctx) * 100)) : 0;
  const usedLabel = `${Math.round(used / 1000)}k`;
  const label = ctx ? `${usedLabel} / ${Math.round(ctx / 1000)}k` : usedLabel;
  return { pct, label };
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
  const { isAdmin, auth } = useAuth();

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

  // ---- agent / model popover ----------------------------------------------
  const [bindingOpen, setBindingOpen] = useState(false);
  const isAdminUser = isAdmin || auth?.role === "admin";

  const agentsQuery = useQuery({
    queryKey: queryKeys.agents,
    queryFn: ({ signal }) =>
      apiGet<{ items: CatalogRow[] }>("/agents", { signal }),
    enabled: bindingOpen && isAdminUser,
  });
  const profilesQuery = useQuery({
    queryKey: queryKeys.profiles,
    queryFn: ({ signal }) =>
      apiGet<{ items: CatalogRow[] }>("/model_profiles/choices", { signal }),
    enabled: bindingOpen,
  });

  const binding = session.binding;
  const isGraph = binding != null && binding.kind === "graph";
  const currentAgentId =
    binding != null && binding.kind === "agent" ? binding.agent_id : null;
  const [pendingAgent, setPendingAgent] = useState<string | null>(null);
  const [pendingProfile, setPendingProfile] = useState<string | null>(null);

  // Reset the pending selection whenever the popover closes.
  useEffect(() => {
    if (!bindingOpen) {
      setPendingAgent(null);
      setPendingProfile(null);
    }
  }, [bindingOpen]);

  const applyBinding = async (): Promise<void> => {
    if (binding == null) return;
    const body: Record<string, unknown> =
      binding.kind === "agent"
        ? {
            kind: "agent",
            agent_id: pendingAgent ?? currentAgentId,
            profile_id: pendingProfile ?? undefined,
          }
        : { kind: "graph", graph_id: binding.graph_id };
    try {
      await apiPost(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/binding`,
        body,
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.session(sid) });
      setBindingOpen(false);
      pushToast({ tone: "success", message: "Binding updated" });
    } catch (err) {
      pushToast({
        tone: "error",
        message: readRefusal(err, "Could not switch").message,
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

  const usage = usageOf(session);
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

      {/* 2. Agent / model popover */}
      <Popover
        open={bindingOpen}
        onOpenChange={setBindingOpen}
        align="end"
        trigger={
          <button
            type="button"
            aria-label="Change agent or model"
            className="flex items-center gap-1 max-sm:min-h-[44px] max-sm:min-w-[44px] max-sm:justify-center"
            data-testid="binding-trigger"
          >
            <Badge tone="neutral">{isGraph ? "graph" : "agent"}</Badge>
          </button>
        }
      >
        <div
          className="w-[280px] max-w-[calc(100vw-16px)]"
          data-testid="binding-popover"
        >
          <div className="flex items-center justify-between">
            <p className="text-[13px] font-medium text-text">Agent and model</p>
            <button
              type="button"
              aria-label="Close"
              onClick={() => setBindingOpen(false)}
              className="rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text"
            >
              <X aria-hidden="true" size={14} />
            </button>
          </div>
          {isGraph ? (
            <p className="mt-2 text-[13px] text-text-secondary">
              This session runs a graph. Switch it to an agent from the agent
              list.
            </p>
          ) : null}
          {isAdminUser ? (
            <label className="mt-2 block text-[13px] text-text-secondary">
              Agent
              <select
                aria-label="Agent"
                value={pendingAgent ?? currentAgentId ?? ""}
                onChange={(e) => setPendingAgent(e.target.value || null)}
                className="mt-1 w-full rounded border border-border-control bg-bg-2 px-2 py-1.5 text-[13px] text-text"
              >
                {(agentsQuery.data?.items ?? []).map((a) => (
                  <option
                    key={a.id ?? ""}
                    value={a.id ?? ""}
                    title={a.description?.trim() || undefined}
                  >
                    {a.name?.trim() || a.id || ""}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          <label className="mt-2 block text-[13px] text-text-secondary">
            Model profile
            <select
              aria-label="Model profile"
              value={pendingProfile ?? ""}
              onChange={(e) => setPendingProfile(e.target.value || null)}
              className="mt-1 w-full rounded border border-border-control bg-bg-2 px-2 py-1.5 text-[13px] text-text"
            >
              <option value="">Session default</option>
              {(profilesQuery.data?.items ?? []).map((p) => (
                <option
                  key={p.id ?? ""}
                  value={p.id ?? ""}
                  title={p.description?.trim() || undefined}
                >
                  {p.name?.trim() || p.id || ""}
                </option>
              ))}
            </select>
          </label>
          <div className="mt-3 flex justify-end gap-2">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setBindingOpen(false)}
              data-testid="binding-cancel"
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              size="sm"
              onClick={() => void applyBinding()}
              data-testid="binding-apply"
            >
              Apply
            </Button>
          </div>
        </div>
      </Popover>

      {/* 3. Context usage pill (desktop only: it is secondary metadata) */}
      {usage.label !== "" ? (
        <Tooltip content={`Context used: ${usage.pct}%`}>
          <span
            className="max-sm:hidden rounded-full border border-border-subtle bg-bg-2 px-2 py-0.5 font-mono text-[12px] tracking-[0.04em] tabular-nums text-text-secondary"
            data-testid="usage-pill"
          >
            {usage.label}
          </span>
        </Tooltip>
      ) : null}

      {/* 4. Controls */}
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
            void act(
              () =>
                apiPost(
                  `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/compact`,
                  {},
                ),
              "History compacted",
            )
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
      </DropdownMenu>
    </header>
  );
}

// Exported for the usage pill test.
export { usageOf };
