import { useCallback, useEffect, useRef, useState } from "react";
import { WRONG_ADDRESS } from "@/lib/ws-close";

export type BrowserControl = "person" | "agent" | "approval" | "ended";

export interface BrowserTab {
  id: string;
  title: string;
  url: string;
  active: boolean;
}

export interface BrowserState {
  running: boolean;
  control: BrowserControl;
  may_control: boolean;
}

export interface BrowserFrame {
  data: string;
  width: number;
  height: number;
}

export type BrowserInput =
  | { type: "shown" }
  | {
      type: "mouse";
      kind: "move" | "down" | "up" | "wheel";
      x: number;
      y: number;
      button: "none" | "left" | "middle" | "right";
      clicks: number;
      dx: number;
      dy: number;
      modifiers: number;
    }
  | {
      type: "key";
      kind: "down" | "up";
      key: string;
      code: string;
      text: string;
      modifiers: number;
      key_code: number;
    }
  | { type: "text"; text: string }
  | { type: "select_all" }
  | { type: "copy" }
  | { type: "back" }
  | { type: "reload" }
  | { type: "clear_sign_ins" }
  | { type: "go"; url: string }
  | { type: "tab"; id: string }
  | { type: "close_tab"; id: string };

export interface LiveBrowser {
  state: BrowserState | null;
  tabs: BrowserTab[];
  frame: BrowserFrame | null;
  problem: string | null;
  lost: string | null;
  send: (message: BrowserInput) => void;
  reconnect: () => void;
  clearProblem: () => void;
}

const CONTROLS: BrowserControl[] = ["person", "agent", "approval", "ended"];

// The words for each close code, as the terminal's are.
function lostWords(code: number, reason: string): string {
  if (code === 4401) {
    return "You were signed out. Sign in again to watch the browser.";
  }
  if (code === 4403 && reason === "forbidden_origin") return WRONG_ADDRESS;
  if (code === 4403) {
    return "You need full access to this workspace to watch its browser.";
  }
  if (code === 4404) {
    return "This session no longer exists.";
  }
  return "Connection lost. This is usually transient.";
}

const COPY_REFUSED = "Your browser did not allow the copy.";

// One WebSocket per (sid, retry) run, closed on cleanup. A `cancelled` flag
// keeps the socket's late events from touching the state of a newer run.
export function useLiveBrowser(sid: string): LiveBrowser {
  const [state, setState] = useState<BrowserState | null>(null);
  const [tabs, setTabs] = useState<BrowserTab[]>([]);
  const [frame, setFrame] = useState<BrowserFrame | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [lost, setLost] = useState<string | null>(null);
  const [retryToken, setRetryToken] = useState(0);
  const sockRef = useRef<WebSocket | null>(null);

  // biome-ignore lint/correctness/useExhaustiveDependencies: retryToken is the trigger, never read inside; bumping it re-runs this effect
  useEffect(() => {
    let cancelled = false;
    setLost(null);

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/v1/sessions/${encodeURIComponent(sid)}/browser/live`;
    const sock = new WebSocket(url);
    sockRef.current = sock;

    sock.onmessage = (ev: MessageEvent) => {
      if (cancelled || typeof ev.data !== "string") return;
      let msg: Record<string, unknown>;
      try {
        msg = JSON.parse(ev.data) as Record<string, unknown>;
      } catch {
        return;
      }
      if (typeof msg !== "object" || msg === null) return;
      if (msg.type === "state") {
        if (
          typeof msg.running !== "boolean" ||
          !CONTROLS.includes(msg.control as BrowserControl) ||
          typeof msg.may_control !== "boolean"
        ) {
          return;
        }
        setState({
          running: msg.running,
          control: msg.control as BrowserControl,
          may_control: msg.may_control,
        });
        if (!msg.running) {
          setFrame(null);
          setTabs([]);
        }
      } else if (msg.type === "frame") {
        if (
          typeof msg.data === "string" &&
          typeof msg.width === "number" &&
          typeof msg.height === "number"
        ) {
          setFrame({
            data: msg.data,
            width: msg.width,
            height: msg.height,
          });
        }
      } else if (msg.type === "tabs") {
        if (!Array.isArray(msg.tabs)) return;
        const rows: BrowserTab[] = [];
        for (const row of msg.tabs) {
          if (typeof row !== "object" || row === null) continue;
          const tab = row as Record<string, unknown>;
          if (typeof tab.id !== "string") continue;
          rows.push({
            id: tab.id,
            title: typeof tab.title === "string" ? tab.title : "",
            url: typeof tab.url === "string" ? tab.url : "",
            active: tab.active === true,
          });
        }
        setTabs(rows);
      } else if (msg.type === "copied") {
        const text = typeof msg.text === "string" ? msg.text : "";
        if (navigator.clipboard != null) {
          navigator.clipboard.writeText(text).catch(() => {
            setProblem(COPY_REFUSED);
          });
        } else {
          setProblem(COPY_REFUSED);
        }
      } else if (msg.type === "problem") {
        setProblem(typeof msg.message === "string" ? msg.message : null);
      }
    };

    sock.onclose = (ev: CloseEvent) => {
      if (cancelled) return;
      setLost(lostWords(ev.code, ev.reason));
    };

    return () => {
      cancelled = true;
      try {
        sock.close();
      } catch {
        // Already closed.
      }
      sockRef.current = null;
    };
  }, [sid, retryToken]);

  const send = useCallback((message: BrowserInput) => {
    const sock = sockRef.current;
    if (sock != null && sock.readyState === WebSocket.OPEN) {
      sock.send(JSON.stringify(message));
    }
  }, []);

  const reconnect = useCallback(() => setRetryToken((n) => n + 1), []);
  const clearProblem = useCallback(() => setProblem(null), []);

  return { state, tabs, frame, problem, lost, send, reconnect, clearProblem };
}
