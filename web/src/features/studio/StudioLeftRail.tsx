import { type ReactNode, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { ChevronRight, Plus } from "lucide-react";
import { apiGet } from "@/api/client";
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
import { useDialogStore, useResizeStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import { useAuth } from "@/features/auth/useAuth";
import { DeleteSessionDialog } from "./session/DeleteSessionDialog";
import { olderText } from "./session-tree";
import { SessionTree } from "./SessionTree";
import { useWorkspaces } from "./use-workspaces";
import { useSessionTree } from "./use-workspace-sessions";
import { linksFrom, ofWorkspace, type TreeLink } from "./workspace-links";
import type {
  PendingYieldItem,
  PendingYieldsResp,
  SessionTreeRow,
  Workspace,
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
              // One key per open request; a session can have several.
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
        className="flex shrink-0 grow flex-col p-3"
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
                      onCopyId={(id, what) => void copy(id, what)}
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
  onCopyId: (id: string, what: string) => void;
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
            <ContextMenuItem
              onSelect={() => onCopyId(ws.id ?? "", "Workspace ID")}
            >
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
        <WorkspaceSessions
          wsId={ws.id ?? ""}
          wsLabel={label}
          onCopyId={(id) => onCopyId(id, "Session ID")}
        />
      ) : null}
    </li>
  );
}

// The session trees of one expanded workspace.
function WorkspaceSessions({
  wsId,
  wsLabel,
  onCopyId,
}: {
  wsId: string;
  wsLabel: string;
  onCopyId: (id: string) => void;
}) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const query = useSessionTree(wsId);
  const [deleting, setDeleting] = useState<SessionTreeRow | null>(null);
  const open = /\/(?:s|m|canvas|graph|audit)\/([^/]+)$/.exec(pathname)?.[1];

  const openSession = (row: SessionTreeRow) =>
    navigate(
      `/studio/w/${encodeURIComponent(row.workspace_id)}/s/${encodeURIComponent(row.session_id)}`,
    );

  // The other workspace's list opens too, so that the real row is on screen.
  const goTo = (workspaceId: string, sessionId: string | null) => {
    const preferences = usePreferences.getState();
    if (!preferences.expandedWorkspaceIds[workspaceId]) {
      preferences.toggleWorkspaceExpanded(workspaceId);
    }
    const workspace = `/studio/w/${encodeURIComponent(workspaceId)}`;
    if (sessionId === null) {
      preferences.setActiveWorkspace(workspaceId);
      navigate(workspace);
      return;
    }
    navigate(`${workspace}/s/${encodeURIComponent(sessionId)}`);
  };
  const openLink = (link: TreeLink) =>
    goTo(
      link.workspaceId,
      link.rows.length === 1 ? (link.rows[0]?.session_id ?? null) : null,
    );
  const openStarter = (row: SessionTreeRow) => {
    if (row.parent_workspace_id && row.parent_session_id) {
      goTo(row.parent_workspace_id, row.parent_session_id);
    }
  };

  const items = query.data?.items ?? [];
  let body: ReactNode;
  if (query.isLoading) {
    body = (
      <div className="ml-7 flex flex-col gap-2 py-1">
        <Skeleton className="h-6 w-full" />
        <Skeleton className="h-6 w-4/5" />
      </div>
    );
  } else if (items.length === 0) {
    body = (
      <p className="ml-7 py-1 text-[12px] text-text-muted">
        {query.isError ? "Could not load the sessions." : "No sessions yet."}
      </p>
    );
  } else {
    body = (
      <div className="ml-2 py-1">
        <SessionTree
          items={ofWorkspace(items, wsId)}
          more={query.data?.more}
          links={linksFrom(items, wsId)}
          currentId={open ? decodeURIComponent(open) : null}
          label={`Sessions of ${wsLabel}`}
          onOpen={openSession}
          onOpenLink={openLink}
          onOpenStarter={openStarter}
          menu={(row) => (
            <>
              <ContextMenuItem onSelect={() => openSession(row)}>
                Open
              </ContextMenuItem>
              {row.below.total > 0 ? (
                <ContextMenuItem
                  onSelect={() =>
                    navigate(
                      `/studio/w/${encodeURIComponent(row.workspace_id)}/m/${encodeURIComponent(row.session_id)}`,
                    )
                  }
                >
                  Multiplexed Chat
                </ContextMenuItem>
              ) : null}
              {row.parent_workspace_id ? (
                <ContextMenuItem onSelect={() => openStarter(row)}>
                  Open the session that started it
                </ContextMenuItem>
              ) : null}
              <ContextMenuItem onSelect={() => onCopyId(row.session_id)}>
                Copy session ID
              </ContextMenuItem>
              {row.deletable ? (
                <ContextMenuItem danger onSelect={() => setDeleting(row)}>
                  Delete session
                </ContextMenuItem>
              ) : null}
            </>
          )}
        />
        {query.data && query.data.older > 0 ? (
          <p className="py-1 pl-5 pr-2 text-[12px] text-text-muted">
            {olderText(query.data.older)}
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <>
      {body}
      {deleting ? (
        <DeleteSessionDialog
          wid={deleting.workspace_id}
          sid={deleting.session_id}
          name={deleting.name ?? deleting.session_id}
          onClose={() => setDeleting(null)}
        />
      ) : null}
    </>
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
