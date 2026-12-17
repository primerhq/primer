// The session canvas viewer. The snapshot renders inside an OPAQUE-origin
// sandboxed iframe (sandbox="allow-scripts allow-forms", NEVER
// allow-same-origin): the frame's only script control is the /canvas/frame
// route's own CSP. Console and frame talk over a MessageChannel established
// by the legacy handshake (primer.canvas.connect, protocol 1); the console
// accepts nothing from the frame tree on window after the port is up.
//
// Wire: GET  /v1/workspaces/{wid}/sessions/{sid}/canvas   (the snapshot)
//       POST /v1/workspaces/{wid}/sessions/{sid}/canvas/events (a click)
//       DELETE /v1/workspaces/{wid}/sessions/{sid}/canvas (clear)
// SSE canvas.* events invalidate the ["canvas", sid] query, so the snapshot
// refreshes automatically when the agent draws.
import { useCallback, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Eraser } from "lucide-react";
import { apiDelete, apiGet, apiPost, readRefusal } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import {
  Banner,
  Button,
  EmptyState,
  Skeleton,
  useToastStore,
} from "@/components/ui";
import { useAuth } from "@/features/auth/useAuth";
import { retainWorkspaceTap } from "../session/tap-hub";
import type { WorkspaceSession } from "@/api/types";

interface CanvasSettings {
  media_policy?: string;
  media_allowlist?: string[];
  strict_mode?: boolean;
}

interface CanvasSnapshot {
  session_id: string;
  workspace_id: string;
  rev: number;
  event_seq: number;
  element_count: number;
  elements: Record<string, Record<string, unknown>>;
  values: Record<string, unknown>;
  settings: CanvasSettings;
  file_urls: Record<string, string>;
  frame_url: string | null;
}

// ---- frame message validation (the legacy contract, ported) ------------------

const FRAME_MAX_BYTES = 16 * 1024;
const ID_RE = /^[a-z][a-z0-9_]{0,31}$/;
const EVENT_KINDS = new Set([
  "click",
  "change",
  "emit",
  "set_value",
  "play",
  "pause",
  "ended",
  "open",
]);

function isFrameId(v: unknown): v is string {
  return typeof v === "string" && ID_RE.test(v);
}

type FrameMessage =
  | { type: "ready"; protocol: number }
  | {
      type: "event";
      element: string;
      kind: string;
      value?: unknown;
      name?: string;
      data?: unknown;
      position?: number;
    }
  | { type: "open_link"; url: string; element?: string }
  | { type: "copy"; element: string; text: string }
  | { type: "error"; message: string };

function validateFrameMessage(msg: unknown): FrameMessage | null {
  if (msg == null || typeof msg !== "object") return null;
  const m = msg as Record<string, unknown>;
  if (typeof m.type !== "string") return null;
  if (JSON.stringify(m).length > FRAME_MAX_BYTES) return null;
  switch (m.type) {
    case "ready":
      return m.protocol === 1 ? { type: "ready", protocol: 1 } : null;
    case "event": {
      if (!isFrameId(m.element)) return null;
      if (typeof m.kind !== "string" || !EVENT_KINDS.has(m.kind)) return null;
      const out: Extract<FrameMessage, { type: "event" }> = {
        type: "event",
        element: m.element,
        kind: m.kind,
      };
      if (m.value !== undefined) out.value = m.value;
      if (typeof m.name === "string") out.name = m.name;
      if (m.data !== undefined) out.data = m.data;
      if (typeof m.position === "number") out.position = m.position;
      return out;
    }
    case "open_link": {
      if (typeof m.url !== "string" || m.url === "") return null;
      if (!/^(https?:|mailto:)/i.test(m.url)) return null;
      const out: Extract<FrameMessage, { type: "open_link" }> = {
        type: "open_link",
        url: m.url,
      };
      if (m.element !== undefined) {
        if (!isFrameId(m.element)) return null;
        out.element = m.element;
      }
      return out;
    }
    case "copy": {
      if (!isFrameId(m.element)) return null;
      if (typeof m.text !== "string" || m.text.length > 10_000) return null;
      return { type: "copy", element: m.element, text: m.text };
    }
    case "error": {
      if (typeof m.message !== "string" || m.message.length > 500) return null;
      return { type: "error", message: m.message };
    }
    default:
      return null;
  }
}

// The theme the frame draws with, read from the app's own design tokens.
function canvasThemeVars(): Record<string, string> {
  const g = (name: string): string => {
    try {
      return getComputedStyle(document.documentElement).getPropertyValue(name);
    } catch {
      return "";
    }
  };
  return {
    "--cv-bg": g("--bg-1"),
    "--cv-surface": g("--bg-2"),
    "--cv-fg": g("--text"),
    "--cv-muted": g("--text-muted"),
    "--cv-accent": g("--accent"),
    "--cv-accent-fg": g("--accent-fg"),
    "--cv-danger": g("--danger"),
    "--cv-border": g("--border-subtle"),
    "--cv-radius": g("--r-md"),
    "--cv-font": g("--font-ui"),
    "--cv-mono": g("--font-mono"),
  };
}

export interface CanvasViewerProps {
  wid: string;
  sid: string;
}

export function CanvasViewer({ wid, sid }: CanvasViewerProps) {
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);
  const { auth } = useAuth();
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const portRef = useRef<MessagePort | null>(null);
  const readyRef = useRef(false);
  const [frameLoadCount, setFrameLoadCount] = useState(0);
  // Busy marks: elements clicked and not yet answered, keyed by the (rev,
  // event_seq) they were clicked at. A snapshot where either moved clears
  // them (the agent answered, or the server refused).
  const busyRef = useRef<Record<string, { rev: number; seq: number }>>({});
  const [busyIds, setBusyIds] = useState<string[]>([]);
  const errorsSeenRef = useRef<Set<string>>(new Set());
  const snapshotRef = useRef<CanvasSnapshot | null>(null);

  const snapshotQuery = useQuery({
    queryKey: ["canvas", sid],
    queryFn: ({ signal }) =>
      apiGet<CanvasSnapshot>(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/canvas`,
        { signal },
      ),
    enabled: sid !== "",
    // SSE canvas.* events invalidate this key; the poll only comes back
    // while the stream is degraded.
    refetchInterval: useFallbackPollMs(15_000),
  });

  // The tap's canvas frame (class "canvas") is a REFRESH signal, not data:
  // a frame for this session re-reads the snapshot.
  useEffect(() => {
    if (wid === "" || sid === "") return undefined;
    return retainWorkspaceTap(wid, (frame) => {
      if (frame.class !== "canvas") return;
      if (frame.session_id !== sid) return;
      void queryClient.invalidateQueries({ queryKey: ["canvas", sid] });
    });
  }, [wid, sid, queryClient]);

  // The session row, for the run_html identity rule (only the creator may
  // run Html at once, and only when strict_mode is off).
  const sessionQuery = useQuery({
    queryKey: ["session", sid],
    queryFn: ({ signal }) =>
      apiGet<WorkspaceSession>(`/sessions/${encodeURIComponent(sid)}`, {
        signal,
      }),
    enabled: sid !== "",
  });

  const snapshot = snapshotQuery.data ?? null;
  snapshotRef.current = snapshot;

  const runHtml =
    snapshot != null &&
    snapshot.settings.strict_mode !== true &&
    auth?.principal != null &&
    sessionQuery.data?.initiated_by != null &&
    auth.principal.type === sessionQuery.data.initiated_by.type &&
    auth.principal.id === sessionQuery.data.initiated_by.id;

  const pushState = useCallback((): void => {
    const port = portRef.current;
    const d = snapshotRef.current;
    if (port == null || d == null) return;
    port.postMessage({
      type: "state",
      rev: d.rev,
      elements: d.elements,
      values: d.values,
      settings: d.settings,
      file_urls: d.file_urls,
      own_origin: window.location.origin,
      theme: canvasThemeVars(),
      run_html: runHtml,
    });
  }, [runHtml]);

  const postEvent = useCallback(
    (body: Record<string, unknown>): void => {
      void apiPost(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/canvas/events`,
        body,
      ).then(
        () => undefined,
        (err: unknown) => {
          // A refused or failed POST answers the click too: the person can
          // press the control again.
          const element = body.element;
          if (typeof element === "string" && busyRef.current[element] != null) {
            delete busyRef.current[element];
            setBusyIds(Object.keys(busyRef.current));
          }
          pushToast({
            tone: "error",
            message: readRefusal(err, "Couldn't send that to the agent")
              .message,
          });
        },
      );
    },
    [wid, sid, pushToast],
  );

  // The port message handler: validated frame messages only.
  const onPortMessage = useCallback(
    (ev: MessageEvent): void => {
      const m = validateFrameMessage(ev.data);
      if (m == null) return;
      switch (m.type) {
        case "ready":
          readyRef.current = true;
          pushState();
          return;
        case "event": {
          const d = snapshotRef.current;
          if (d != null) {
            busyRef.current[m.element] = { rev: d.rev, seq: d.event_seq };
            setBusyIds(Object.keys(busyRef.current));
          }
          const body: Record<string, unknown> = {
            element: m.element,
            kind: m.kind,
          };
          if (m.value !== undefined) body.value = m.value;
          if (m.name !== undefined) body.name = m.name;
          if (m.data !== undefined) body.data = m.data;
          if (m.position !== undefined) body.position = m.position;
          postEvent(body);
          return;
        }
        case "open_link":
          window.open(m.url, "_blank", "noopener,noreferrer");
          return;
        case "copy":
          void navigator.clipboard
            .writeText(m.text)
            .then(() => pushToast({ tone: "success", message: "Copied" }))
            .catch(() =>
              pushToast({ tone: "error", message: "Could not copy" }),
            );
          return;
        case "error": {
          // Toast the first of each message only (max 5 distinct): a looping
          // Html element must not flood the chrome.
          if (errorsSeenRef.current.has(m.message)) return;
          if (errorsSeenRef.current.size >= 5) return;
          errorsSeenRef.current.add(m.message);
          pushToast({ tone: "error", message: m.message });
          return;
        }
      }
    },
    [pushState, postEvent, pushToast],
  );

  // The bridge: a fresh MessageChannel per frame load; the handshake posts
  // to the frame's window (port1 transferred), then everything rides the
  // port. Re-runs on every load event so the post lands with the renderer
  // listening.
  // biome-ignore lint/correctness/useExhaustiveDependencies: frameLoadCount is the trigger, never read inside; every iframe load re-runs this effect
  useEffect(() => {
    const frame = iframeRef.current;
    if (frame == null || frame.contentWindow == null) return undefined;
    if (typeof MessageChannel !== "function") return undefined;
    const channel = new MessageChannel();
    const port = channel.port2;
    portRef.current = port;
    port.onmessage = onPortMessage;
    try {
      frame.contentWindow.postMessage(
        { type: "primer.canvas.connect", protocol: 1 },
        "*",
        [channel.port1],
      );
    } catch {
      // The frame may not be ready to receive yet; the next load retries.
    }
    return () => {
      port.onmessage = null;
      portRef.current = null;
      readyRef.current = false;
      try {
        port.close();
      } catch {
        // Already closed.
      }
    };
  }, [frameLoadCount, onPortMessage]);

  // Re-post state whenever the snapshot the frame draws changes; clear busy
  // marks whose (rev, event_seq) has moved.
  useEffect(() => {
    if (snapshot == null) return;
    if (readyRef.current) pushState();
    const cleared = Object.keys(busyRef.current).filter((id) => {
      const mark = busyRef.current[id];
      return (
        mark != null &&
        (mark.rev !== snapshot.rev || mark.seq !== snapshot.event_seq)
      );
    });
    if (cleared.length > 0) {
      for (const id of cleared) delete busyRef.current[id];
      setBusyIds(Object.keys(busyRef.current));
    }
  }, [snapshot, pushState]);

  const clearMutation = useMutation({
    mutationFn: () =>
      apiDelete(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/canvas`,
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["canvas", sid] });
      pushToast({ tone: "success", message: "Canvas cleared" });
    },
    onError: (err: unknown) =>
      pushToast({ tone: "error", message: readRefusal(err).message }),
  });

  if (snapshotQuery.isPending) {
    return (
      <div className="flex flex-col gap-3 p-4" data-testid="canvas-loading">
        <Skeleton className="h-8 w-1/4" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }
  if (snapshotQuery.error != null || snapshot == null) {
    return (
      <div className="p-4">
        <Banner
          tone="danger"
          title="Could not read the canvas"
          onRetry={() => void snapshotQuery.refetch()}
        >
          {readRefusal(snapshotQuery.error).message}
        </Banner>
      </div>
    );
  }

  if (snapshot.frame_url == null) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <EmptyState
          icon={Eraser}
          heading="No canvas frame on this install"
          guidance="The server has no /canvas/frame shell configured."
        />
      </div>
    );
  }

  if (snapshot.element_count === 0) {
    return (
      <div className="flex h-full flex-col">
        <CanvasToolbar
          onClear={() => clearMutation.mutate()}
          clearing={clearMutation.isPending}
          busyIds={busyIds}
        />
        <div className="flex flex-1 items-center justify-center">
          <EmptyState
            icon={Eraser}
            heading="Nothing on the canvas yet"
            guidance="Ask the agent to draw something, or click a control the agent added."
          />
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col">
      <CanvasToolbar
        onClear={() => clearMutation.mutate()}
        clearing={clearMutation.isPending}
        busyIds={busyIds}
      />
      <iframe
        ref={iframeRef}
        title="Agent canvas"
        src={snapshot.frame_url}
        onLoad={() => setFrameLoadCount((n) => n + 1)}
        // OPAQUE origin: never allow-same-origin. The frame's only script
        // control is the /canvas/frame route's CSP.
        sandbox="allow-scripts allow-forms"
        allow="autoplay"
        referrerPolicy="no-referrer"
        className="min-h-0 w-full flex-1 border-0"
        data-testid="canvas-frame"
      />
    </div>
  );
}

function CanvasToolbar({
  onClear,
  clearing,
  busyIds,
}: {
  onClear: () => void;
  clearing: boolean;
  busyIds: string[];
}): React.ReactNode {
  return (
    <div className="flex shrink-0 items-center gap-2 border-b border-border-subtle px-3 py-2">
      <span className="text-[13px] font-medium text-text">Canvas</span>
      {busyIds.length > 0 ? (
        <span className="text-[12px] text-text-muted">
          Waiting on the agent for {busyIds.length} control
          {busyIds.length === 1 ? "" : "s"}...
        </span>
      ) : null}
      <span className="flex-1" />
      <Button
        variant="ghost"
        size="sm"
        busy={clearing}
        onClick={onClear}
        data-testid="canvas-clear"
      >
        Clear canvas
      </Button>
    </div>
  );
}
