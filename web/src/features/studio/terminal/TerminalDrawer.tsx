// The integrated terminal drawer: a lazy xterm.js surface over the
// workspace PTY WebSocket. xterm and its CSS load ONLY with this chunk, so
// cold boot carries zero bytes of terminal. The root carries
// data-terminal-root="true" so the global-shortcut guard (Ctrl+K, Ctrl+J,
// Ctrl+\, Alt+N) never hijacks shell editing inside the PTY.
//
// Wire protocol (primer/api/routers/terminal.py + the legacy console):
//   client -> server: binary frames carry keystrokes; JSON
//     {"resize": {"cols": N, "rows": M}} carries a resize.
//   server -> client: binary frames carry PTY output; JSON {"exit": code}
//     announces a clean shell exit. Close codes: 4401 signed out,
//     4403 access denied, 4404 workspace gone, 1011 terminal_unsupported the
//     workspace has no terminal (not tried again), anything else transient.
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { X } from "lucide-react";
import { Button } from "@/components/ui";
import { WRONG_ADDRESS } from "@/lib/ws-close";
import { usePreferences } from "@/stores/preferences";
import { useWorkspaces } from "../use-workspaces";

// The drawer's own height bounds (the preferences store clamps too).
const MIN_HEIGHT = 120;
const MAX_HEIGHT = 520;

const NO_TERMINAL = "This workspace has no terminal.";

type ConnState = "connecting" | "connected" | "disconnected";

export interface TerminalDrawerProps {
  workspaceId: string;
}

export function TerminalDrawer({ workspaceId }: TerminalDrawerProps) {
  const hostRef = useRef<HTMLDivElement>(null);
  const termRef = useRef<Terminal | null>(null);
  const sockRef = useRef<WebSocket | null>(null);
  const [conn, setConn] = useState<ConnState>("connecting");
  const [denial, setDenial] = useState<string | null>(null);
  const [retryToken, setRetryToken] = useState(0);
  const setTerminalOpen = usePreferences((s) => s.setTerminalOpen);
  const terminalHeight = usePreferences((s) => s.terminalHeight);
  const setTerminalHeight = usePreferences((s) => s.setTerminalHeight);
  const { data: workspacePage } = useWorkspaces();
  const navigate = useNavigate();

  const workspaceName =
    workspacePage?.items?.find((w) => w.id === workspaceId)?.name ??
    workspaceId;

  // The PTY connection: one socket per (workspace, retry) run. The effect
  // closes its own socket on cleanup; a `cancelled` flag keeps the socket's
  // late close event from stomping the state of a newer run.
  // biome-ignore lint/correctness/useExhaustiveDependencies: retryToken is the trigger, never read inside; bumping it re-runs this effect
  useEffect(() => {
    const host = hostRef.current;
    if (host == null) return undefined;
    let cancelled = false;
    setConn("connecting");
    setDenial(null);

    // The theme reads the app's own tokens at construction: xterm needs real
    // color values, not var() references.
    const rootStyle = getComputedStyle(document.documentElement);
    const token = (name: string, fallback: string): string =>
      rootStyle.getPropertyValue(name).trim() || fallback;
    const term = new Terminal({
      fontFamily: "IBM Plex Mono, ui-monospace, monospace",
      fontSize: 13,
      theme: {
        background: "transparent",
        foreground: token("--text", "#e7e7e7"),
        cursor: token("--accent", "#61d46a"),
        cursorAccent: token("--bg", "#101010"),
        selectionBackground: token("--accent-dim", "rgba(97,212,106,0.2)"),
      },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host);
    fit.fit();
    termRef.current = term;

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url =
      `${proto}//${window.location.host}/v1/workspaces/${encodeURIComponent(workspaceId)}/terminal` +
      `?cols=${term.cols}&rows=${term.rows}`;
    const sock = new WebSocket(url);
    sock.binaryType = "arraybuffer";
    sockRef.current = sock;

    sock.onopen = () => {
      if (!cancelled) setConn("connected");
    };
    sock.onmessage = (ev: MessageEvent) => {
      if (typeof ev.data === "string") {
        try {
          const msg = JSON.parse(ev.data) as { exit?: number };
          if (typeof msg.exit === "number") {
            term.writeln(`\r\n[process exited with code ${msg.exit}]`);
          }
        } catch {
          // Control noise: ignore.
        }
        return;
      }
      term.write(new Uint8Array(ev.data as ArrayBuffer));
    };
    sock.onclose = (ev: CloseEvent) => {
      if (cancelled) return;
      setConn("disconnected");
      if (ev.code === 4403 && ev.reason === "forbidden_origin") {
        setDenial(WRONG_ADDRESS);
      } else if (ev.code === 4403) {
        setDenial(
          "The terminal is disabled for this workspace. An admin can enable per-workspace user access on the workspace settings.",
        );
      } else if (ev.code === 4401) {
        setDenial(
          "You were signed out, so the shell closed. Sign in again to use the terminal.",
        );
      } else if (ev.code === 4404) {
        setDenial("This workspace no longer exists.");
      } else if (ev.code === 1011 && ev.reason === "terminal_unsupported") {
        setDenial(NO_TERMINAL);
      } else {
        setDenial("Connection lost. This is usually transient.");
      }
    };

    const dataDisposable = term.onData((data) => {
      if (sock.readyState === WebSocket.OPEN) {
        sock.send(new TextEncoder().encode(data));
      }
    });
    const resizeDisposable = term.onResize((size) => {
      if (sock.readyState === WebSocket.OPEN) {
        sock.send(
          JSON.stringify({ resize: { cols: size.cols, rows: size.rows } }),
        );
      }
    });

    // Auto-fit: a ResizeObserver keeps the PTY matched to the drawer; the
    // fit itself fires the resize frame through term.onResize.
    const observer = new ResizeObserver(() => {
      try {
        fit.fit();
      } catch {
        // The terminal may be mid-dispose; the next observer tick recovers.
      }
    });
    observer.observe(host);

    return () => {
      cancelled = true;
      observer.disconnect();
      dataDisposable.dispose();
      resizeDisposable.dispose();
      try {
        sock.close();
      } catch {
        // Already closed.
      }
      term.dispose();
      termRef.current = null;
      sockRef.current = null;
    };
  }, [workspaceId, retryToken]);

  // Drag-to-resize: pointer capture keeps the drag alive outside the handle;
  // pointercancel and blur both end it, so a lost pointer never sticks.
  const dragState = useRef<{ startY: number; startHeight: number } | null>(
    null,
  );
  const onHandleDown = (e: React.PointerEvent): void => {
    e.preventDefault();
    (e.target as HTMLElement).setPointerCapture(e.pointerId);
    dragState.current = { startY: e.clientY, startHeight: terminalHeight };
  };
  const onHandleMove = (e: React.PointerEvent): void => {
    const drag = dragState.current;
    if (drag == null) return;
    // Dragging UP grows the drawer (its top edge moves up).
    const next = drag.startHeight + (drag.startY - e.clientY);
    setTerminalHeight(Math.min(MAX_HEIGHT, Math.max(MIN_HEIGHT, next)));
  };
  const endDrag = (e: React.PointerEvent): void => {
    dragState.current = null;
    (e.target as HTMLElement).releasePointerCapture(e.pointerId);
  };
  const endDragBlur = (): void => {
    dragState.current = null;
  };

  const statusLabel: Record<ConnState, string> = {
    connecting: "Connecting",
    connected: "Connected",
    disconnected: "Disconnected",
  };

  return (
    <section
      aria-label="Terminal"
      data-terminal-root="true"
      className="flex shrink-0 flex-col border-t border-border-subtle bg-bg-1"
      style={{ height: terminalHeight }}
      data-testid="terminal-drawer"
    >
      <hr
        aria-orientation="horizontal"
        aria-label="Resize terminal"
        className="h-1.5 shrink-0 cursor-row-resize border-0 bg-transparent hover:bg-accent-dim"
        onPointerDown={onHandleDown}
        onPointerMove={onHandleMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onBlur={endDragBlur}
        data-testid="terminal-resize-handle"
      />
      <header className="flex h-9 shrink-0 items-center gap-2 border-b border-border-subtle px-3">
        <span className="text-[13px] font-medium text-text">Terminal</span>
        <span className="truncate text-[12px] text-text-muted">
          {workspaceName}
        </span>
        <span
          className={
            conn === "connected"
              ? "rounded-full bg-success-dim px-2 py-0.5 text-[12px] text-success"
              : conn === "connecting"
                ? "rounded-full bg-info-dim px-2 py-0.5 text-[12px] text-info"
                : "rounded-full bg-danger-dim px-2 py-0.5 text-[12px] text-danger"
          }
          data-testid="terminal-status"
        >
          {statusLabel[conn]}
        </span>
        <span className="flex-1" />
        {conn === "disconnected" && denial !== NO_TERMINAL ? (
          <Button
            variant="secondary"
            size="sm"
            onClick={() => setRetryToken((n) => n + 1)}
            data-testid="terminal-reconnect"
          >
            Reconnect
          </Button>
        ) : null}
        <Button
          variant="ghost"
          size="sm"
          onClick={() => termRef.current?.clear()}
        >
          Clear
        </Button>
        <button
          type="button"
          aria-label="Close terminal"
          onClick={() => setTerminalOpen(false)}
          className="rounded-md p-1.5 text-text-muted hover:bg-bg-hover hover:text-text"
          data-testid="terminal-close"
        >
          <X aria-hidden="true" size={14} />
        </button>
      </header>
      <div className="relative min-h-0 flex-1">
        {/* The PTY host stays mounted across denial states: the effect only
            ever attaches to THIS node, and the denial reads as an overlay. */}
        <div ref={hostRef} className="h-full px-2 pb-2" />
        {denial != null ? (
          <div
            className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-bg-1 p-6 text-center"
            role="alert"
            data-testid="terminal-denied"
          >
            <p className="max-w-[52ch] text-[13px] text-text-secondary">
              {denial}
            </p>
            {denial.includes("no longer exists") ? (
              <Button
                variant="secondary"
                size="sm"
                onClick={() => navigate(`/studio`)}
              >
                Back to workspaces
              </Button>
            ) : null}
          </div>
        ) : null}
      </div>
    </section>
  );
}
