import { lazy, Suspense, useEffect, useMemo, useRef } from "react";
import {
  Link,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useSearchParams,
} from "react-router-dom";
import { MessageSquare, Rocket } from "lucide-react";
import { Sheet, Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useViewport } from "@/lib/use-viewport";
import { useDialogStore, useResizeStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import {
  MachineOfflineBanner,
  useOfflineMachine,
} from "./MachineOfflineBanner";
import { BROWSER_PARAM } from "./browser/use-browser";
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
// The tab host (and every viewer behind it: CodeMirror, xterm, Mermaid,
// graph) loads on demand: the first paint carries the shell only.
const TabGroupsHost = lazy(() =>
  import("./tabs/TabGroupsHost").then((m) => ({ default: m.TabGroupsHost })),
);
// The terminal drawer loads ONLY when it is open: cold boot carries zero
// bytes of xterm.
const TerminalDrawer = lazy(() =>
  import("./terminal/TerminalDrawer").then((m) => ({
    default: m.TerminalDrawer,
  })),
);
// The browser pop-up loads ONLY when the address asks for it: cold boot
// carries zero bytes of the viewer.
const BrowserDialog = lazy(() =>
  import("./browser/BrowserDialog").then((m) => ({
    default: m.BrowserDialog,
  })),
);

// The studio's three-column shell: left rail, center pane, right panel,
// plus the optional bottom terminal drawer. Sidebars collapse in focus
// mode; splitters drag with clean pointer-event cleanup.
export function StudioLayout() {
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const activeWorkspaceId = usePreferences((s) => s.activeWorkspaceId);
  const { data: workspacePage } = useWorkspaces();

  // The workspace id lives INSIDE the outer /studio/* splat, not in a named
  // param at this level: "w/ws-1/s/sess-1" -> "ws-1". Reading useParams()
  // here would always miss it and clobber every deep link.
  const urlWid = useMemo(() => {
    const match = /^\/studio\/w\/([^/]+)/.exec(location.pathname);
    return match != null ? match[1] : null;
  }, [location.pathname]);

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
  const { isMobile } = useViewport();

  const showLeft = leftRailOpen && !focusMode;
  const showRight = rightPanelOpen && !focusMode;
  const panelWid = urlWid ?? activeWorkspaceId;

  return (
    <div className="flex min-h-0 flex-1">
      {!isMobile && showLeft ? (
        <Suspense
          fallback={
            <Skeleton className="h-full w-[260px] shrink-0 rounded-none" />
          }
        >
          <StudioLeftRail />
        </Suspense>
      ) : null}
      {!isMobile && showLeft ? (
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

      <main className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {urlWid != null ? (
          <MachineOfflineBanner key={urlWid} workspaceId={urlWid} />
        ) : null}
        <Routes>
          <Route index element={<StudioWelcome />} />
          <Route path="w/:wid" element={<StudioWorkspaceHome />} />
          {/* Every document route (session, files, wiki, audit, diff, graph)
              renders inside the tab host, which syncs the URL with the tabs
              store. */}
          <Route
            path="w/:wid/*"
            element={
              <Suspense fallback={<SessionFallback />}>
                <TabGroupsHost />
              </Suspense>
            }
          />
          <Route path="*" element={<StudioWelcome />} />
        </Routes>

        {terminalOpen && panelWid != null && !isMobile ? (
          <Suspense
            fallback={
              <section
                aria-label="Loading terminal"
                className="shrink-0 border-t border-border-subtle bg-bg-1"
                style={{ height: terminalHeight }}
              >
                <Skeleton className="h-full w-full rounded-none" />
              </section>
            }
          >
            <TerminalDrawer workspaceId={panelWid} />
          </Suspense>
        ) : null}
      </main>

      {!isMobile && showRight ? (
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
      {!isMobile && showRight && panelWid ? (
        <Suspense
          fallback={
            <Skeleton className="h-full w-[260px] shrink-0 rounded-none" />
          }
        >
          <StudioRightPanel workspaceId={panelWid} />
        </Suspense>
      ) : null}
      {isMobile ? (
        <>
          {/* On phones the sidebars never sit inline: they open as full
              Sheets with scrim, Close, Escape dismiss and focus trap. */}
          <Sheet
            open={showLeft}
            onOpenChange={(open) =>
              usePreferences.getState().setLeftRailOpen(open)
            }
            title="Spaces"
            description="Workspaces and their sessions"
          >
            <Suspense fallback={<Skeleton className="h-40 w-full" />}>
              <StudioLeftRail embedded />
            </Suspense>
          </Sheet>
          <Sheet
            open={showRight}
            onOpenChange={(open) =>
              usePreferences.getState().setRightPanelOpen(open)
            }
            title="Files, subscriptions and audit"
          >
            {panelWid != null ? (
              <Suspense fallback={<Skeleton className="h-40 w-full" />}>
                <StudioRightPanel embedded workspaceId={panelWid} />
              </Suspense>
            ) : null}
          </Sheet>
        </>
      ) : null}
      {searchParams.has(BROWSER_PARAM) ? (
        <Suspense fallback={null}>
          <BrowserDialog />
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
      aria-label={`Resize ${side === "left" ? "workspace sidebar" : "files, subscriptions and audit panel"}`}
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
  const offline = useOfflineMachine(
    /^\/studio\/w\/([^/]+)/.exec(location.pathname)?.[1] ?? null,
  );
  const [title, hint] = !inWorkspace
    ? [
        "Welcome to Primer",
        "Sessions are workstreams that run inside workspaces. Start with one.",
      ]
    : offline != null
      ? [
          "This workspace is offline",
          "Its machine has to reconnect first. You can pick another workspace from the sidebar.",
        ]
      : [
          "This workspace is ready",
          "Start a session here, or pick another workspace from the sidebar.",
        ];

  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-6 p-8">
      <div className="max-w-[52ch] text-center">
        <h1 className="text-[20px] font-semibold text-text">{title}</h1>
        <p className="mt-2 text-[14px] text-text-secondary">{hint}</p>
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

// The calm placeholder behind the tab host chunk while it loads.
function SessionFallback() {
  return (
    <section
      aria-label="Loading documents"
      className="flex flex-1 flex-col gap-3 p-6"
    >
      <Skeleton className="h-10 w-full" />
      <Skeleton className="h-24 w-full" />
      <Skeleton className="h-24 w-2/3" />
    </section>
  );
}
