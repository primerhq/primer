import { create } from "zustand";
import type { QueryClient } from "@tanstack/react-query";
import { queryKeys } from "@/api/query-client";

// One row of the platform event log as the SSE stream delivers it
// (primer/model/event.py Event, redacted for visibility).
export interface PlatformEvent {
  id: number;
  event_type: string;
  workspace_id?: string | null;
  session_id?: string | null;
  [key: string]: unknown;
}

export type StreamStatus =
  "idle" | "connecting" | "live" | "reconnecting" | "offline";

interface EventStreamState {
  status: StreamStatus;
  lastEventId: number | null;
  setStatus: (status: StreamStatus) => void;
  setLastEventId: (id: number) => void;
}

export const useEventStreamStore = create<EventStreamState>((set) => ({
  status: "idle",
  lastEventId: null,
  setStatus: (status) => set({ status }),
  setLastEventId: (id) => set({ lastEventId: id }),
}));

// Map one event onto the query keys it invalidates. Prefix matching on the
// dotted type; CRUD kinds derive the same way the server catalog does.
export function invalidateQueriesForEvent(
  qc: QueryClient,
  ev: PlatformEvent,
): void {
  const t = ev.event_type;
  const wid = ev.workspace_id ?? null;
  const sid = ev.session_id ?? null;

  if (t.startsWith("session.")) {
    qc.invalidateQueries({ queryKey: queryKeys.allSessions });
    if (wid) qc.invalidateQueries({ queryKey: queryKeys.sessions(wid) });
    if (sid) {
      qc.invalidateQueries({ queryKey: queryKeys.session(sid) });
      qc.invalidateQueries({ queryKey: queryKeys.sessionWaits(sid) });
    }
    return;
  }
  if (t.startsWith("approval.")) {
    qc.invalidateQueries({ queryKey: queryKeys.pendingYields });
    if (wid && sid) {
      qc.invalidateQueries({ queryKey: queryKeys.sessionGates(wid, sid) });
    }
    qc.invalidateQueries({ queryKey: queryKeys.approvals });
    qc.invalidateQueries({ queryKey: queryKeys.allSessions });
    return;
  }
  if (t === "workspace.file_changed") {
    if (wid) qc.invalidateQueries({ queryKey: ["files", wid] });
    return;
  }
  if (t.startsWith("workspace.")) {
    qc.invalidateQueries({ queryKey: queryKeys.workspaces });
    if (wid) qc.invalidateQueries({ queryKey: queryKeys.workspaceAccess(wid) });
    return;
  }
  if (t.startsWith("agent.")) {
    qc.invalidateQueries({ queryKey: queryKeys.agents });
    return;
  }
  if (t.startsWith("graph.")) {
    qc.invalidateQueries({ queryKey: queryKeys.graphs });
    if (t.startsWith("graph.node_") && sid) {
      qc.invalidateQueries({ queryKey: queryKeys.session(sid) });
    }
    return;
  }
  if (t.startsWith("toolset.")) {
    qc.invalidateQueries({ queryKey: queryKeys.toolsets });
    qc.invalidateQueries({ queryKey: queryKeys.tools });
    return;
  }
  if (
    t.startsWith("provider.") ||
    t.startsWith("llm_provider.") ||
    t.startsWith("workspace_provider.") ||
    t.startsWith("channel_provider.")
  ) {
    qc.invalidateQueries({ queryKey: queryKeys.providers });
    return;
  }
  if (t.startsWith("model_profile.")) {
    qc.invalidateQueries({ queryKey: queryKeys.profiles });
    return;
  }
  if (t.startsWith("workspace_template.")) {
    qc.invalidateQueries({ queryKey: queryKeys.templates });
    return;
  }
  if (t.startsWith("collection.")) {
    qc.invalidateQueries({ queryKey: queryKeys.collections });
    return;
  }
  if (t.startsWith("trigger.")) {
    qc.invalidateQueries({ queryKey: queryKeys.triggers });
    return;
  }
  if (t.startsWith("channel.")) {
    qc.invalidateQueries({ queryKey: queryKeys.channels });
    return;
  }
  if (t.startsWith("secret.")) {
    qc.invalidateQueries({ queryKey: queryKeys.secrets });
    return;
  }
  if (t.startsWith("approval_policy.")) {
    qc.invalidateQueries({ queryKey: queryKeys.approvals });
    return;
  }
  if (t.startsWith("user.")) {
    qc.invalidateQueries({ queryKey: queryKeys.users });
    return;
  }
  if (t.startsWith("api_token.")) {
    qc.invalidateQueries({ queryKey: queryKeys.apiTokens });
    return;
  }
  if (t.startsWith("canvas.")) {
    if (sid) qc.invalidateQueries({ queryKey: ["canvas", sid] });
  }
}

const BACKOFF_MIN_MS = 1000;
const BACKOFF_MAX_MS = 30_000;

// Connect the SSE stream. Returns a disconnect function. Gap-free resume:
// every delivered event's id is tracked and passed back as ?after_id= on
// reconnect; the browser's own Last-Event-ID header covers EventSource's
// built-in reconnects.
export function connectEventStream(
  qc: QueryClient,
  url = "/v1/events/stream",
): () => void {
  if (typeof EventSource === "undefined") {
    useEventStreamStore.getState().setStatus("offline");
    return () => undefined;
  }
  let es: EventSource | null = null;
  let attempt = 0;
  let closed = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let wasDegraded = false;

  const store = useEventStreamStore.getState;

  function open(): void {
    if (closed) return;
    store().setStatus("connecting");
    const last = store().lastEventId;
    const target = last != null ? `${url}?after_id=${last}` : url;
    es = new EventSource(target, { withCredentials: true });

    es.addEventListener("ready", () => {
      attempt = 0;
      store().setStatus("live");
      if (wasDegraded) {
        // Reconnect after an error: sync anything the stream missed.
        wasDegraded = false;
        void qc.invalidateQueries({ refetchType: "active" });
      }
    });

    es.addEventListener("event", (message) => {
      let ev: PlatformEvent;
      try {
        ev = JSON.parse((message as MessageEvent).data) as PlatformEvent;
      } catch {
        return;
      }
      if (typeof ev.id === "number") store().setLastEventId(ev.id);
      invalidateQueriesForEvent(qc, ev);
    });

    es.onerror = () => {
      es?.close();
      es = null;
      wasDegraded = true;
      const delay = Math.min(BACKOFF_MAX_MS, BACKOFF_MIN_MS * 2 ** attempt);
      attempt += 1;
      store().setStatus(attempt > 3 ? "offline" : "reconnecting");
      timer = setTimeout(open, delay);
    };
  }

  open();

  return () => {
    closed = true;
    if (timer) clearTimeout(timer);
    es?.close();
    es = null;
    store().setStatus("idle");
  };
}

// false while the stream is live (SSE keeps data fresh); baseMs only when
// degraded or offline, so polling comes back exactly when needed.
export function useFallbackPollMs(baseMs = 15_000): number | false {
  const status = useEventStreamStore((s) => s.status);
  return status === "live" ? false : baseMs;
}
