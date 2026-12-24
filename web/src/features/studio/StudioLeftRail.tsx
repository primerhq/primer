import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { ChevronRight, Plus } from "lucide-react";
import { apiGet, apiPost } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import {
  Badge,
  ContextMenu,
  ContextMenuItem,
  Skeleton,
  Tooltip,
  useToastStore,
} from "@/components/ui";
import { cn } from "@/lib/cn";
import { relativeTime } from "@/lib/time";
import { useDialogStore, useResizeStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import { useAuth } from "@/features/auth/useAuth";
import { useWorkspaces } from "./use-workspaces";
import type {
  PendingYieldItem,
  PendingYieldsResp,
  Workspace,
  WorkspaceSession,
} from "@/api/types";

// The studio's left rail: what needs a human, then the workspace tree.
// Expanding a tree row NEVER changes the active workspace: the two live
// in separate store fields on purpose. `embedded` drops the fixed width
// and border for use inside a mobile Sheet.
export function StudioLeftRail({
  embedded = false,
}: {
  embedded?: boolean;
} = {}) {
  const navigate = useNavigate();
  const pushToast = useToastStore((s) => s.push);
  const { auth } = useAuth();
  const { data: yields } = usePendingYields();
  const { data: workspacePage, isLoading } = useWorkspaces();

  const workspaces = workspacePage?.items ?? [];
  const userId = auth?.principal?.id ?? null;

  const copy = async (text: string, what: string): Promise<void> => {
    try {
      await navigator.clipboard.writeText(text);
      pushToast({ tone: "success", message: `${what} copied` });
    } catch {
      pushToast({
        tone: "error",
        message: `Could not copy ${what.toLowerCase()}`,
      });
    }
  };

  const groups = groupWorkspaces(workspaces, userId);
  const showGroupHeaders = groups.length > 1;
  const items = yields?.items ?? [];
  const resizing = useResizeStore((s) => s.resizing);
  const railWidth = usePreferences((s) => s.leftRailWidth);

  return (
    <aside
      aria-label="Workspace sidebar"
      className={cn(
        "flex flex-col overflow-y-auto",
        embedded
          ? "w-full"
          : cn(
              "shrink-0 border-r border-border-subtle bg-bg-1",
              !resizing && "transition-[width] duration-150 ease-out",
            ),
      )}
      style={embedded ? undefined : { width: railWidth }}
    >
      {/* Section 1: needs you. ALWAYS rendered: the rail is the first place
          a human looks, so the section (and its New session button) never
          vanishes when the queue is empty. */}
      <section
        aria-label="Needs you"
        className="border-b border-border-subtle p-3"
      >
        <div className="mb-2 flex items-center gap-2">
          <p className="text-[12px] font-semibold uppercase tracking-wide text-text-muted">
            Needs you
          </p>
          <Badge
            tone={items.length > 0 ? "attention" : "neutral"}
            className="tabular-nums"
          >
            {yields?.total ?? yields?.items.length ?? 0}
          </Badge>
          <Tooltip content="New session" side="bottom">
            <button
              type="button"
              aria-label="New session"
              onClick={() =>
                useDialogStore.getState().setSessionDialogOpen(true)
              }
              className="ml-auto rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-text"
            >
              <Plus aria-hidden="true" size={14} />
            </button>
          </Tooltip>
        </div>
        {items.length === 0 ? (
          <p className="text-[12px] text-text-muted">All caught up</p>
        ) : (
          <ul className="flex flex-col gap-1">
            {items.map((item, index) => (
              // One row per SESSION (the global list collapses a session with
              // several open gates into one), keyed on its primary gate's id
              // when the row has one, so a row that changes gate keeps its
              // slot instead of remounting under a new key.
              <li
                key={`${item.session_id}-${item.kind}-${item.gate_id ?? item.tool_call_id ?? index}`}
              >
                <button
                  type="button"
                  onClick={() =>
                    navigate(
                      `/studio/w/${encodeURIComponent(item.workspace_id)}/s/${encodeURIComponent(item.session_id)}`,
                    )
                  }
                  className="w-full rounded-md px-2 py-1.5 text-left hover:bg-bg-hover"
                >
                  <p className="truncate text-[13px] text-text">
                    {item.session_name ?? item.session_id}
                  </p>
                  <p className="text-[12px] text-attention">
                    {yieldStatusWords(item.kind)}
                  </p>
                  {yieldPreview(item) != null ? (
                    <p className="truncate text-[12px] text-text-muted">
                      {yieldPreview(item)}
                    </p>
                  ) : null}
                  {item.workspace_name ? (
                    <p className="truncate text-[12px] text-text-muted">
                      {item.workspace_name}
                    </p>
                  ) : null}
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* Section 2: the workspace tree. */}
      <section
        aria-label="Workspaces"
        className="flex min-h-0 flex-1 flex-col p-3"
      >
        <div className="mb-2 flex items-center gap-2">
          <p className="text-[12px] font-semibold uppercase tracking-wide text-text-muted">
            Workspaces
          </p>
          <Tooltip content="New workspace" side="bottom">
            <button
              type="button"
              aria-label="New workspace"
              onClick={() =>
                useDialogStore.getState().setWorkspaceDialogOpen(true)
              }
              className="ml-auto rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-text"
            >
              <Plus aria-hidden="true" size={14} />
            </button>
          </Tooltip>
        </div>

        {isLoading ? (
          <div className="flex flex-col gap-2">
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-8 w-3/4" />
          </div>
        ) : workspaces.length === 0 ? (
          <p className="px-2 text-[13px] text-text-muted">
            No workspaces yet. Create one to get started.
          </p>
        ) : (
          <div className="flex flex-col gap-3">
            {groups.map(([title, items]) => (
              <div key={title}>
                {showGroupHeaders ? (
                  <p className="mb-1 px-2 text-[12px] text-text-muted">
                    {title}
                  </p>
                ) : null}
                <ul className="flex flex-col gap-0.5">
                  {items.map((ws) => (
                    <WorkspaceRow
                      key={ws.id ?? ""}
                      ws={ws}
                      onCopyId={(id) => void copy(id, "Workspace ID")}
                    />
                  ))}
                </ul>
              </div>
            ))}
          </div>
        )}
      </section>
    </aside>
  );
}

// Mine / Shared with me / Public, non-empty groups only.
function groupWorkspaces(
  workspaces: Workspace[],
  userId: string | null,
): Array<[string, Workspace[]]> {
  const mine: Workspace[] = [];
  const shared: Workspace[] = [];
  const pub: Workspace[] = [];
  for (const ws of workspaces) {
    const access = ws.access;
    if (userId && access?.owners?.includes(userId)) mine.push(ws);
    else if (access?.public) pub.push(ws);
    else shared.push(ws);
  }
  const groups: Array<[string, Workspace[]]> = [];
  if (mine.length > 0) groups.push(["Mine", mine]);
  if (shared.length > 0) groups.push(["Shared with me", shared]);
  if (pub.length > 0) groups.push(["Public", pub]);
  return groups;
}

// Plain-language status for a pending attention item.
function yieldStatusWords(kind: PendingYieldItem["kind"]): string {
  if (kind === "approval") return "Needs your approval";
  if (kind === "ask") return "Waiting for your input";
  return "Waiting to resume";
}

// The tool name (approval rows) or the prompt (ask / parked rows) preview.
function yieldPreview(item: PendingYieldItem): string | null {
  if (item.kind === "approval") return item.approval?.tool_name ?? null;
  return item.prompt ?? null;
}

// One tree row: a chevron that only expands (never hijacks the active
// workspace) and a name button that selects and navigates.
function WorkspaceRow({
  ws,
  onCopyId,
}: {
  ws: Workspace;
  onCopyId: (id: string) => void;
}) {
  const navigate = useNavigate();
  const expanded = usePreferences((s) =>
    Boolean(s.expandedWorkspaceIds[ws.id ?? ""]),
  );
  const toggleExpanded = usePreferences((s) => s.toggleWorkspaceExpanded);
  const setActiveWorkspace = usePreferences((s) => s.setActiveWorkspace);
  const label = ws.name ?? ws.id ?? "workspace";

  return (
    <li>
      <ContextMenu
        menu={
          <>
            <ContextMenuItem
              onSelect={() =>
                useDialogStore.getState().setSessionDialogOpen(true)
              }
            >
              New session
            </ContextMenuItem>
            <ContextMenuItem
              onSelect={() =>
                navigate(`/studio/w/${encodeURIComponent(ws.id ?? "")}`)
              }
            >
              Open workspace
            </ContextMenuItem>
            <ContextMenuItem onSelect={() => onCopyId(ws.id ?? "")}>
              Copy workspace ID
            </ContextMenuItem>
          </>
        }
      >
        <div className="flex items-center gap-1">
          <button
            type="button"
            aria-expanded={expanded}
            aria-label={`${expanded ? "Collapse" : "Expand"} workspace ${label}`}
            onClick={() => toggleExpanded(ws.id ?? "")}
            className="rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text"
          >
            <ChevronRight
              aria-hidden="true"
              size={13}
              className={cn(
                "transition-transform duration-150",
                expanded && "rotate-90",
              )}
            />
          </button>
          <button
            type="button"
            onClick={() => {
              setActiveWorkspace(ws.id ?? null);
              navigate(`/studio/w/${encodeURIComponent(ws.id ?? "")}`);
            }}
            className="min-w-0 flex-1 truncate rounded-md px-1 py-1.5 text-left text-[13px] text-text-secondary hover:bg-bg-hover hover:text-text"
          >
            {label}
          </button>
        </div>
      </ContextMenu>
      {expanded ? (
        <WorkspaceSessions wsId={ws.id ?? ""} onCopyId={onCopyId} />
      ) : null}
    </li>
  );
}

// Recent sessions of one expanded workspace. Scoped find, one page, and
// the SSE-invalidated fallback poll only.
function WorkspaceSessions({
  wsId,
  onCopyId,
}: {
  wsId: string;
  onCopyId: (id: string) => void;
}) {
  const navigate = useNavigate();
  const query = useQuery({
    queryKey: queryKeys.sessions(wsId),
    queryFn: ({ signal }) =>
      apiPost<{ items: WorkspaceSession[] }>(
        "/sessions/find",
        {
          predicate: {
            kind: "predicate",
            left: { kind: "field", name: "workspace_id" },
            op: "=",
            right: { kind: "value", value: wsId },
          },
          page: { kind: "offset", offset: 0, length: 30 },
          order_by: [{ field: "created_at", direction: "desc" }],
        },
        { signal },
      ),
    refetchInterval: useFallbackPollMs(15_000),
  });

  if (query.isLoading) {
    return (
      <ul className="ml-7 flex flex-col gap-2 py-1">
        <Skeleton className="h-6 w-full" />
        <Skeleton className="h-6 w-4/5" />
      </ul>
    );
  }

  const items = query.data?.items ?? [];
  if (items.length === 0) {
    return (
      <p className="ml-7 py-1 text-[12px] text-text-muted">No sessions yet.</p>
    );
  }

  return (
    <ul className="ml-7 flex flex-col gap-0.5 py-1">
      {items.map((s) => (
        <li key={s.id ?? ""}>
          <ContextMenu
            menu={
              <>
                <ContextMenuItem
                  onSelect={() =>
                    navigate(
                      `/studio/w/${encodeURIComponent(wsId)}/s/${encodeURIComponent(s.id ?? "")}`,
                    )
                  }
                >
                  Open
                </ContextMenuItem>
                <ContextMenuItem onSelect={() => onCopyId(s.id ?? "")}>
                  Copy session ID
                </ContextMenuItem>
              </>
            }
          >
            <button
              type="button"
              onClick={() =>
                navigate(
                  `/studio/w/${encodeURIComponent(wsId)}/s/${encodeURIComponent(s.id ?? "")}`,
                )
              }
              className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-bg-hover"
            >
              <StatusDot
                status={s.status}
                endedReason={s.ended_reason ?? null}
                parkedStatus={s.parked_status ?? null}
                turnStatus={s.turn_status ?? null}
              />
              <span className="min-w-0 flex-1 truncate text-[13px] text-text-secondary">
                {s.name ?? s.id}
              </span>
              <span className="shrink-0 text-[12px] tabular-nums text-text-muted">
                {relativeTime(s.last_turn_at ?? s.created_at)}
              </span>
            </button>
          </ContextMenu>
        </li>
      ))}
    </ul>
  );
}

// Primer's real model: a plain idle "waiting" session is NORMAL; only a
// park (parked_status) needs attention and only a live turn_status means
// the session is actively running.
function StatusDot({
  status,
  endedReason,
  parkedStatus,
  turnStatus,
}: {
  status: string;
  endedReason: string | null;
  parkedStatus: string | null;
  turnStatus: string | null;
}) {
  const parked = parkedStatus === "parked" || parkedStatus === "resumable";
  const running =
    turnStatus === "running" ||
    turnStatus === "claimable" ||
    turnStatus === "arming";
  const failed = status === "ended" && endedReason === "failed";
  const tone = parked
    ? "bg-attention"
    : running
      ? "bg-success"
      : failed
        ? "bg-danger"
        : "bg-text-muted/60";
  const label = parked
    ? "Needs attention"
    : running
      ? "Running"
      : failed
        ? "Failed"
        : status === "ended"
          ? "Ended"
          : "Idle";
  return (
    <span
      role="status"
      aria-label={label}
      className={cn("h-2 w-2 shrink-0 rounded-full", tone)}
    />
  );
}

function usePendingYields() {
  return useQuery({
    queryKey: queryKeys.pendingYields,
    queryFn: ({ signal }) =>
      apiGet<PendingYieldsResp>("/yields/pending", { signal }),
    refetchInterval: useFallbackPollMs(15_000),
  });
}
