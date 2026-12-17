import { lazy, Suspense, useEffect, useRef } from "react";
import {
  Link,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
} from "react-router-dom";
import { MessageSquare, Rocket, X } from "lucide-react";
import { Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useDialogStore, useResizeStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import { useWorkspaces } from "./use-workspaces";

// The collapsible panels load on demand: they are off by default on
// narrow screens and in focus mode, so the first paint never pays for
// them, and their skeletons cover the chunk fetch.
const StudioLeftRail = lazy(() =>
  import("./StudioLeftRail").then((m) => ({ default: m.StudioLeftRail })),
);
const StudioRightPanel = lazy(() =>
  import("./StudioRightPanel").then((m) => ({
    default: m.StudioRightPanel,
  })),
);
// The session surface loads on demand: the first paint carries the shell, and
// the session chunk (virtualized transcript, streaming store, composer) arrives
// only when a session route is opened. Keeping it lazy is what holds the initial
// cold-boot JS under the 140 KiB gzipped budget.
const SessionView = lazy(() =>
  import("./session/SessionView").then((m) => ({
    default: m.SessionView,
  })),
);

// The studio's three-column shell: left rail, center pane, right panel,
// plus the optional bottom terminal drawer. Sidebars collapse in focus
// mode; splitters drag with clean pointer-event cleanup.
export function StudioLayout() {
  const { wid: urlWid } = useParams();
  const navigate = useNavigate();
  const activeWorkspaceId = usePreferences((s) => s.activeWorkspaceId);
  const { data: workspacePage } = useWorkspaces();

  // Resolve the workspace: the URL wins; otherwise the active workspace,
  // otherwise the first available one, synced into the URL with replace
  // (the guard on urlWid keeps this from looping).
  useEffect(() => {
    if (urlWid) return;
    const candidate =
      activeWorkspaceId ?? workspacePage?.items?.[0]?.id ?? null;
    if (candidate) {
      usePreferences.getState().setActiveWorkspace(candidate);
      navigate(`/studio/w/${encodeURIComponent(candidate)}`, { replace: true });
    }
  }, [urlWid, activeWorkspaceId, workspacePage, navigate]);

  const leftRailOpen = usePreferences((s) => s.leftRailOpen);
  const rightPanelOpen = usePreferences((s) => s.rightPanelOpen);
  const focusMode = usePreferences((s) => s.focusMode);
  const terminalOpen = usePreferences((s) => s.terminalOpen);
  const terminalHeight = usePreferences((s) => s.terminalHeight);
  const resizing = useResizeStore((s) => s.resizing);

  const showLeft = leftRailOpen && !focusMode;
  const showRight = rightPanelOpen && !focusMode;
  const panelWid = urlWid ?? activeWorkspaceId;

  return (
    <div className="flex min-h-0 flex-1">
      {showLeft ? (
        <Suspense
          fallback={
            <Skeleton className="h-full w-[260px] shrink-0 rounded-none" />
          }
        >
          <StudioLeftRail />
        </Suspense>
      ) : null}
      {showLeft ? (
        <Splitter
          side="left"
          resizing={resizing}
          onDrag={(delta) =>
            usePreferences
              .getState()
              .setLeftRailWidth(usePreferences.getState().leftRailWidth + delta)
          }
        />
      ) : null}

      <main className="flex min-w-0 flex-1 flex-col">
        <Routes>
          <Route index element={<StudioWelcome />} />
          <Route path="w/:wid" element={<StudioWorkspaceHome />} />
          <Route
            path="w/:wid/s/:sid"
            element={
              <Suspense fallback={<SessionFallback />}>
                <SessionView />
              </Suspense>
            }
          />
          <Route
            path="w/:wid/files/*"
            element={<RouteHeader title="Files" />}
          />
          <Route path="w/:wid/wiki/*" element={<RouteHeader title="Wiki" />} />
          <Route
            path="w/:wid/audit/:sid"
            element={<RouteHeader title="Audit" />}
          />
          <Route path="*" element={<StudioWelcome />} />
        </Routes>

        {terminalOpen ? <TerminalDrawer height={terminalHeight} /> : null}
      </main>

      {showRight ? (
        <Splitter
          side="right"
          resizing={resizing}
          onDrag={(delta) =>
            usePreferences
              .getState()
              .setRightPanelWidth(
                usePreferences.getState().rightPanelWidth - delta,
              )
          }
        />
      ) : null}
      {showRight && panelWid ? (
        <Suspense
          fallback={
            <Skeleton className="h-full w-[260px] shrink-0 rounded-none" />
          }
        >
          <StudioRightPanel workspaceId={panelWid} />
        </Suspense>
      ) : null}
    </div>
  );
}

// A drag-to-resize splitter. Pointer capture keeps the drag going outside
// the handle; pointerup, pointercancel and window blur all end it, so a
// lost pointer never leaves a stuck drag.
function Splitter({
  side,
  resizing,
  onDrag,
}: {
  side: "left" | "right";
  resizing: boolean;
  onDrag: (deltaX: number) => void;
}) {
  const lastX = useRef<number | null>(null);
  const setResizing = useResizeStore((s) => s.setResizing);

  return (
    <hr
      aria-orientation="vertical"
      aria-label={`Resize ${side === "left" ? "workspace sidebar" : "files and audit panel"}`}
      className={cn(
        "w-1 shrink-0 cursor-col-resize border-0 bg-transparent hover:bg-accent-dim",
        !resizing && "transition-colors duration-150",
      )}
      onPointerDown={(e) => {
        e.preventDefault();
        (e.target as HTMLElement).setPointerCapture(e.pointerId);
        lastX.current = e.clientX;
        setResizing(true);
      }}
      onPointerMove={(e) => {
        if (lastX.current == null) return;
        const delta = e.clientX - lastX.current;
        lastX.current = e.clientX;
        onDrag(delta);
      }}
      onPointerUp={(e) => {
        lastX.current = null;
        (e.target as HTMLElement).releasePointerCapture(e.pointerId);
        setResizing(false);
      }}
      onPointerCancel={() => {
        lastX.current = null;
        setResizing(false);
      }}
      onBlur={() => {
        lastX.current = null;
        setResizing(false);
      }}
    />
  );
}

// The welcome/empty state: one-click cards, no jargon.
function StudioWelcome() {
  const location = useLocation();
  const inWorkspace = location.pathname.startsWith("/studio/w/");

  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-6 p-8">
      <div className="max-w-[52ch] text-center">
        <h1 className="text-[20px] font-semibold text-text">
          {inWorkspace ? "This workspace is ready" : "Welcome to Primer"}
        </h1>
        <p className="mt-2 text-[14px] text-text-secondary">
          {inWorkspace
            ? "Start a session here, or pick another workspace from the sidebar."
            : "Sessions are workstreams that run inside workspaces. Start with one."}
        </p>
      </div>
      <div className="flex flex-wrap justify-center gap-3">
        <button
          type="button"
          onClick={() => useDialogStore.getState().setSessionDialogOpen(true)}
          className="flex w-[200px] flex-col items-start gap-1 rounded-lg border border-border-subtle bg-bg-elev p-4 text-left hover:border-accent-border hover:bg-bg-hover"
        >
          <MessageSquare aria-hidden="true" size={18} className="text-accent" />
          <span className="text-[14px] font-medium text-text">New chat</span>
          <span className="text-[12px] text-text-muted">
            Start a session in a workspace
          </span>
        </button>
        <button
          type="button"
          onClick={() => useDialogStore.getState().setWorkspaceDialogOpen(true)}
          className="flex w-[200px] flex-col items-start gap-1 rounded-lg border border-border-subtle bg-bg-elev p-4 text-left hover:border-accent-border hover:bg-bg-hover"
        >
          <Rocket aria-hidden="true" size={18} className="text-accent" />
          <span className="text-[14px] font-medium text-text">
            New workspace
          </span>
          <span className="text-[12px] text-text-muted">
            Create a fresh place to work
          </span>
        </button>
        <Link
          to="/platform"
          className="flex w-[200px] flex-col items-start gap-1 rounded-lg border border-border-subtle bg-bg-elev p-4 text-left hover:border-accent-border hover:bg-bg-hover"
        >
          <Rocket aria-hidden="true" size={18} className="text-text-muted" />
          <span className="text-[14px] font-medium text-text">
            Explore Platform
          </span>
          <span className="text-[12px] text-text-muted">
            Agents, graphs, toolsets and more
          </span>
        </Link>
      </div>
    </div>
  );
}

// A workspace with no session selected yet: the same welcome cards.
function StudioWorkspaceHome() {
  return <StudioWelcome />;
}

// The calm placeholder behind the session chunk while it loads.
function SessionFallback() {
  return (
    <section
      aria-label="Loading session"
      className="flex flex-1 flex-col gap-3 p-6"
    >
      <Skeleton className="h-10 w-full" />
      <Skeleton className="h-24 w-full" />
      <Skeleton className="h-24 w-2/3" />
    </section>
  );
}

// The clean route header + placeholder shell the files, wiki and
// audit routes show until Phase 2/3 fills them in.
function RouteHeader({ title }: { title: string }) {
  const location = useLocation();
  return (
    <div className="flex flex-1 flex-col">
      <header className="flex h-10 shrink-0 items-center gap-2 border-b border-border-subtle px-4">
        <h1 className="text-[14px] font-medium text-text">{title}</h1>
        <span className="truncate text-[12px] text-text-muted">
          {location.pathname}
        </span>
      </header>
      <div className="flex flex-1 items-center justify-center p-8">
        <p className="max-w-[48ch] text-center text-[14px] text-text-secondary">
          The {title.toLowerCase()} surface arrives in the next milestone. The
          classic console keeps working until it lands here.
        </p>
      </div>
    </div>
  );
}

// The bottom terminal drawer frame. data-terminal-root marks it for the
// global-shortcut focus guard; Phase 2 mounts the real terminal inside.
function TerminalDrawer({ height }: { height: number }) {
  const setTerminalOpen = usePreferences((s) => s.setTerminalOpen);
  return (
    <section
      aria-label="Terminal"
      data-terminal-root
      className="flex shrink-0 flex-col border-t border-border-subtle bg-bg-1"
      style={{ height }}
    >
      <div className="flex h-8 shrink-0 items-center gap-2 border-b border-border-subtle px-3">
        <span className="text-[12px] font-medium text-text-muted">
          Terminal
        </span>
        <button
          type="button"
          aria-label="Close terminal"
          onClick={() => setTerminalOpen(false)}
          className="ml-auto rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-text"
        >
          <X aria-hidden="true" size={14} />
        </button>
      </div>
      <div className="min-h-0 flex-1 p-3">
        <p className="text-[13px] text-text-muted">
          The integrated terminal arrives in the next milestone.
        </p>
      </div>
    </section>
  );
}
