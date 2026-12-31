// The tab groups host: the ONE component that synchronizes the URL with the
// tabs store. The URL is the source of truth for the PRIMARY group's active
// tab: navigating to a document route opens (or activates) its tab; clicking
// a primary-group tab navigates. A SECOND (split) group lives in the store
// only: its active tab has no URL of its own. All viewers are React.lazy:
// cold boot loads zero bytes of CodeMirror, xterm, Mermaid or any viewer.
import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { FileText } from "lucide-react";
import { EmptyState, Skeleton } from "@/components/ui";
import { ConfirmDialog } from "@/features/platform/shared/ConfirmDialog";
import { cn } from "@/lib/cn";
import { TabBar } from "./TabBar";
import {
  useTabsStore,
  type DocKind,
  type TabGroup,
  type TabItem,
} from "./tabs-store";
import { SessionView } from "../session/SessionView";
import { fileKey, isUnsaved, useDrafts } from "../drafts";

// Every viewer except the session is lazy: its chunk (and CodeMirror, xterm,
// Mermaid inside it) arrives only when a tab of that kind is active.
const FileViewer = lazy(() =>
  import("../viewers/FileViewer").then((m) => ({ default: m.FileViewer })),
);
const WikiViewer = lazy(() =>
  import("../viewers/WikiViewer").then((m) => ({ default: m.WikiViewer })),
);
const DiffViewer = lazy(() =>
  import("../viewers/DiffViewer").then((m) => ({ default: m.DiffViewer })),
);
const AuditViewer = lazy(() =>
  import("../viewers/AuditViewer").then((m) => ({ default: m.AuditViewer })),
);
const CanvasViewer = lazy(() =>
  import("../canvas/CanvasViewer").then((m) => ({ default: m.CanvasViewer })),
);
const GraphRunViewer = lazy(() =>
  import("../viewers/GraphRunViewer").then((m) => ({
    default: m.GraphRunViewer,
  })),
);
const MultiplexView = lazy(() =>
  import("../multiplex/MultiplexView").then((m) => ({
    default: m.MultiplexView,
  })),
);

// ---- the URL grammar --------------------------------------------------------

interface DocRoute {
  kind: DocKind;
  ref: string;
}

// Parse one pathname into a document route. The wid is checked against the
// route's own workspace so a stale tab from another workspace never syncs.
export function parseDocRoute(pathname: string, wid: string): DocRoute | null {
  const prefix = `/studio/w/${encodeURIComponent(wid)}/`;
  if (!pathname.startsWith(prefix)) return null;
  const rest = pathname.slice(prefix.length);
  const cut = rest.indexOf("/");
  const head = cut < 0 ? rest : rest.slice(0, cut);
  const tail = cut < 0 ? "" : rest.slice(cut + 1);
  switch (head) {
    case "s":
      return tail === "" ? null : { kind: "session", ref: tail };
    case "m":
      return tail === "" ? null : { kind: "multiplex", ref: tail };
    case "files":
      return tail === "" ? null : { kind: "file", ref: tail };
    case "wiki":
      return tail === "" ? null : { kind: "wiki", ref: tail };
    case "audit":
      return tail === "" ? null : { kind: "audit", ref: tail };
    case "diff":
      return tail === "" ? null : { kind: "diff", ref: tail };
    case "canvas":
      return tail === "" ? null : { kind: "canvas", ref: tail };
    case "graph":
      return tail === "" ? null : { kind: "graph", ref: tail };
    default:
      return null;
  }
}

export function urlForTab(tab: TabItem, wid: string): string {
  const w = encodeURIComponent(wid);
  const r = encodeURIComponent(tab.ref);
  switch (tab.kind) {
    case "session":
      return `/studio/w/${w}/s/${r}`;
    case "multiplex":
      return `/studio/w/${w}/m/${r}`;
    case "file":
      return `/studio/w/${w}/files/${tab.ref.split("/").map(encodeURIComponent).join("/")}`;
    case "wiki":
      return `/studio/w/${w}/wiki/${tab.ref.split("/").map(encodeURIComponent).join("/")}`;
    case "audit":
      return `/studio/w/${w}/audit/${r}`;
    case "diff":
      return `/studio/w/${w}/diff/${r}`;
    case "canvas":
      return `/studio/w/${w}/canvas/${r}`;
    case "graph":
      return `/studio/w/${w}/graph/${r}`;
  }
}

function titleForDoc(route: DocRoute): string {
  switch (route.kind) {
    case "session":
      return `Session ${route.ref.slice(0, 8)}`;
    case "multiplex":
      return "Multiplexed Chat";
    case "file": {
      const parts = route.ref.split("/");
      return parts[parts.length - 1] ?? route.ref;
    }
    case "wiki":
      return route.ref;
    case "diff":
      return `Diff ${route.ref.slice(0, 7)}`;
    case "audit":
      return "Audit";
    case "canvas":
      return "Canvas";
    case "graph":
      return "Graph";
  }
}

// ---- unsaved work ------------------------------------------------------------

const keyOf = (tab: TabItem): string => fileKey(tab.workspaceId, tab.ref);

// The closing tabs that are the last view of a file with unsaved edits.
function lostByClosing(closing: TabItem[]): TabItem[] {
  const staying = new Set(
    useTabsStore
      .getState()
      .groups.flatMap((g) => g.tabs)
      .filter((t) => t.kind === "file" && !closing.includes(t))
      .map(keyOf),
  );
  const { files } = useDrafts.getState();
  return closing.filter(
    (t) =>
      t.kind === "file" && !staying.has(keyOf(t)) && isUnsaved(files[keyOf(t)]),
  );
}

// ---- the host ----------------------------------------------------------------

export function TabGroupsHost() {
  const location = useLocation();
  const navigate = useNavigate();
  const params = useParams();
  const wid = params.wid ?? "";

  const groups = useTabsStore((s) => s.groups);
  const openTab = useTabsStore((s) => s.openTab);
  const closeTab = useTabsStore((s) => s.closeTab);
  const closeOtherTabs = useTabsStore((s) => s.closeOtherTabs);
  const setActiveTab = useTabsStore((s) => s.setActiveTab);
  const focusedGroupId = useTabsStore((s) => s.focusedGroupId);
  const focusGroup = useTabsStore((s) => s.focusGroup);
  const splitRight = useTabsStore((s) => s.splitRight);
  const closeSplit = useTabsStore((s) => s.closeSplit);

  // URL -> store: the pathname's document route opens (or activates) its tab
  // in the primary group. openTab is idempotent for an identity already
  // open, so this never duplicates and never navigates back (no loop).
  const route = useMemo(
    () => parseDocRoute(location.pathname, wid),
    [location.pathname, wid],
  );
  useEffect(() => {
    if (route == null || wid === "") return;
    const tab: TabItem = {
      id: `url-${route.kind}-${route.ref}`,
      kind: route.kind,
      workspaceId: wid,
      ref: route.ref,
      title: titleForDoc(route),
    };
    // Every route open is a REAL tab: clicking a session, file, wiki, diff,
    // audit, canvas or graph opens it alongside the existing tabs instead of
    // replacing a preview. The store stays idempotent for an identity
    // already open (activate, never duplicate), so no loop.
    openTab(tab, { promote: true });
  }, [route, wid, openTab]);

  const primary = groups[0];
  const secondary = groups[1] ?? null;

  const activate = (group: TabGroup, tab: TabItem): void => {
    setActiveTab(group.id, tab.id);
    if (primary != null && group.id === primary.id) {
      const nextUrl = urlForTab(tab, wid);
      if (location.pathname !== nextUrl) navigate(nextUrl);
    }
  };

  const closeNow = (group: TabGroup, tab: TabItem): void => {
    const wasActive = group.activeTabId === tab.id;
    closeTab(group.id, tab.id);
    if (primary != null && group.id === primary.id && wasActive) {
      // The primary group's active tab changed: follow it in the URL.
      const next = useTabsStore.getState().groups[0];
      const nextTab = next?.tabs.find((t) => t.id === next.activeTabId);
      navigate(
        nextTab != null
          ? urlForTab(nextTab, wid)
          : `/studio/w/${encodeURIComponent(wid)}`,
      );
    }
  };

  // Every close the person asks for goes through here: unsaved work is asked
  // about once, for all the tabs that would take it with them.
  const [discard, setDiscard] = useState<{
    lost: TabItem[];
    proceed: () => void;
  } | null>(null);
  const askThen = (closing: TabItem[], proceed: () => void): void => {
    const lost = lostByClosing(closing);
    if (lost.length === 0) proceed();
    else setDiscard({ lost, proceed });
  };

  const close = (group: TabGroup, tab: TabItem): void =>
    askThen([tab], () => closeNow(group, tab));

  const closeOthers = (group: TabGroup, tab: TabItem): void =>
    askThen(
      group.tabs.filter((t) => t.id !== tab.id),
      () => {
        closeOtherTabs(group.id, tab.id);
        if (group.activeTabId !== tab.id) activate(group, tab);
      },
    );

  // Split ratio: local state, default half. The splitter drag is clamped.
  const [splitPct, setSplitPct] = useState(50);
  const draggingRef = useRef(false);
  const containerRef = useRef<HTMLDivElement>(null);

  const onSplitterDown = (e: React.PointerEvent): void => {
    e.preventDefault();
    (e.target as HTMLElement).setPointerCapture(e.pointerId);
    draggingRef.current = true;
  };
  const onSplitterMove = (e: React.PointerEvent): void => {
    if (!draggingRef.current) return;
    const box = containerRef.current?.getBoundingClientRect();
    if (box == null || box.width <= 0) return;
    const pct = ((e.clientX - box.left) / box.width) * 100;
    setSplitPct(Math.min(75, Math.max(25, pct)));
  };
  const onSplitterUp = (e: React.PointerEvent): void => {
    draggingRef.current = false;
    (e.target as HTMLElement).releasePointerCapture(e.pointerId);
  };

  const renderViewer = (tab: TabItem): React.ReactNode => {
    switch (tab.kind) {
      case "session":
        return <SessionView wid={tab.workspaceId} sid={tab.ref} />;
      case "multiplex":
        // Keyed by session: another tree is another set of streams and colours.
        return (
          <MultiplexView key={tab.ref} wid={tab.workspaceId} sid={tab.ref} />
        );
      case "file":
        // Keyed by file: a save in flight stays with the editor that sent it.
        return (
          <FileViewer key={keyOf(tab)} wid={tab.workspaceId} path={tab.ref} />
        );
      case "wiki":
        return <WikiViewer wid={tab.workspaceId} path={tab.ref} />;
      case "diff":
        return <DiffViewer wid={tab.workspaceId} sha={tab.ref} />;
      case "audit":
        return <AuditViewer wid={tab.workspaceId} sid={tab.ref} />;
      case "canvas":
        return <CanvasViewer wid={tab.workspaceId} sid={tab.ref} />;
      case "graph":
        return <GraphRunViewer wid={tab.workspaceId} sid={tab.ref} />;
    }
  };

  const renderGroup = (
    group: TabGroup,
    key: string,
    paneStyle?: React.CSSProperties,
  ): React.ReactNode => {
    const active = group.tabs.find((t) => t.id === group.activeTabId) ?? null;
    const isSplit = groups.length > 1;
    return (
      <section
        key={key}
        aria-label={key === "primary" ? "Documents" : "Split documents"}
        className="flex min-h-0 min-w-0 flex-1 flex-col"
        style={paneStyle}
        onPointerDown={() => {
          if (isSplit) focusGroup(group.id);
        }}
      >
        <TabBar
          group={group}
          onActivate={(tab) => activate(group, tab)}
          onClose={(tab) => close(group, tab)}
          onCloseOthers={(tab) => closeOthers(group, tab)}
          isSplit={isSplit}
          isSecondary={key === "secondary"}
          isFocused={isSplit && focusedGroupId === group.id}
          onSplitRight={(tabId) => splitRight(group.id, tabId)}
          onCloseSplit={closeSplit}
        />
        <div className="flex min-h-0 flex-1 flex-col">
          {active == null ? (
            <EmptyState
              icon={FileText}
              heading="No document open"
              guidance="Open a file, session, wiki page, diff, audit log, canvas or graph from the sidebars or the command palette."
            />
          ) : (
            <Suspense
              fallback={
                <div className="flex flex-col gap-3 p-6">
                  <Skeleton className="h-8 w-1/3" />
                  <Skeleton className="h-24 w-full" />
                  <Skeleton className="h-24 w-2/3" />
                </div>
              }
            >
              <div
                className="flex h-full min-h-0 flex-1 flex-col overflow-hidden"
                data-testid={`viewer-${active.kind}`}
              >
                {renderViewer(active)}
              </div>
            </Suspense>
          )}
        </div>
      </section>
    );
  };

  return (
    <div ref={containerRef} className="flex min-h-0 min-w-0 flex-1">
      {renderGroup(
        primary ?? { id: "g1", tabs: [], activeTabId: null },
        "primary",
        secondary != null
          ? { flexBasis: `${splitPct}%`, flexGrow: 0 }
          : undefined,
      )}
      {secondary != null ? (
        <>
          <hr
            aria-orientation="vertical"
            aria-label="Resize split"
            className={cn(
              "w-1 shrink-0 cursor-col-resize border-0 bg-transparent hover:bg-accent-dim",
            )}
            onPointerDown={onSplitterDown}
            onPointerMove={onSplitterMove}
            onPointerUp={onSplitterUp}
            onPointerCancel={() => {
              draggingRef.current = false;
            }}
            onBlur={() => {
              draggingRef.current = false;
            }}
            data-testid="split-handle"
          />
          {renderGroup(secondary, "secondary")}
        </>
      ) : null}
      <ConfirmDialog
        open={discard != null}
        onOpenChange={(open) => {
          if (!open) setDiscard(null);
        }}
        title={
          discard != null && discard.lost.length > 1
            ? `Discard your changes to ${discard.lost.length} files?`
            : `Discard your changes to ${discard?.lost[0]?.title ?? ""}?`
        }
        description={
          discard != null && discard.lost.length > 1
            ? discard.lost.map((t) => t.title).join(", ")
            : undefined
        }
        confirmLabel="Discard changes"
        onConfirm={() => {
          if (discard == null) return;
          useDrafts.getState().dropFiles(discard.lost.map(keyOf));
          discard.proceed();
          setDiscard(null);
        }}
      />
    </div>
  );
}
