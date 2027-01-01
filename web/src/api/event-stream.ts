import { create } from "zustand";
import type { Query, QueryClient } from "@tanstack/react-query";
import { queryKeys } from "@/api/query-client";
import { isPageHidden, watchVisibility } from "@/api/visibility";

// One row of the platform event log as the SSE stream delivers it
// (primer/model/event.py Event, redacted for visibility).
export interface PlatformEvent {
  id: number;
  event_type: string;
  workspace_id?: string | null;
  session_id?: string | null;
  [key: string]: unknown;
}

// "paused": the tab is hidden and holds no stream (see visibility.ts).
export type StreamStatus =
  "idle" | "connecting" | "live" | "reconnecting" | "offline" | "paused";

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

// What each kind of event refreshes on the Platform and System pages, which key
// their queries ["platform", <list path>, ...] and ["system", <name>]. A kind is
// the event type before its dot. The server announces every create, update and
// delete behind each platform path here (see listIsAnnounced).
const PAGE_KEYS: Record<string, string[][]> = {
  agent: [["platform", "/agents"]],
  graph: [["platform", "/graphs"]],
  toolset: [
    ["platform", "/toolsets"],
    ["platform", "/tools"],
    ["system", "mcp-available"],
  ],
  collection: [
    ["platform", "/collections"],
    ["platform", "collection-count"],
  ],
  document: [
    ["platform", "/collections"],
    ["platform", "collection-count"],
  ],
  llm_provider: [["platform", "/llm_providers"]],
  model_profile: [["platform", "/model_profiles"]],
  embedding_provider: [
    ["platform", "/embedding_providers"],
    ["system", "embedding-providers"],
  ],
  semantic_search_provider: [
    ["platform", "/ssp"],
    ["system", "ssp"],
  ],
  approval: [
    ["platform", "/tool_approval/records"],
    ["system", "pending-yields"],
  ],
};

export function listIsAnnounced(path: string): boolean {
  return Object.values(PAGE_KEYS).some((keys) =>
    keys.some(([root, name]) => root === "platform" && name === path),
  );
}

// An open edit form holds its row (useEditRow): reading it again would
// overwrite what the person has typed.
const notHeldByForm = (query: Query) => query.meta?.heldByForm !== true;

// A tree and a group's counts hold sessions of other workspaces, so a change
// anywhere refreshes every one that is on the screen.
const isGroupView = ({ queryKey: key }: Query) =>
  (key[0] === "workspaces" && key[2] === "sessions" && key[3] === "tree") ||
  (key[0] === "session" && key[2] === "descendants");
const notGroupView = (query: Query) => !isGroupView(query);

// Those reads are large and many sessions announce at once: the first
// announcement starts a timer and the later ones ride along, so they refresh
// about once a second. A read still running is waited for, not aborted.
const GROUP_REFRESH_MS = 1000;
const groupTimers = new WeakMap<QueryClient, ReturnType<typeof setTimeout>>();

function refreshGroupViews(qc: QueryClient): void {
  if (groupTimers.has(qc)) return;
  const due = setTimeout(() => {
    groupTimers.delete(qc);
    if (qc.isFetching({ predicate: isGroupView })) refreshGroupViews(qc);
    else void qc.invalidateQueries({ predicate: isGroupView });
  }, GROUP_REFRESH_MS);
  groupTimers.set(qc, due);
}

function dropGroupRefresh(qc: QueryClient): void {
  const due = groupTimers.get(qc);
  if (due) clearTimeout(due);
  groupTimers.delete(qc);
}

// Map one event onto the query keys it invalidates. Prefix matching on the
// dotted type; CRUD kinds derive the same way the server catalog does.
export function invalidateQueriesForEvent(
  qc: QueryClient,
  ev: PlatformEvent,
): void {
  const t = ev.event_type;
  const wid = ev.workspace_id ?? null;
  const sid = ev.session_id ?? null;
  // A graph run announces every node; that changes no list.
  const kind = t.startsWith("graph.node_") ? "" : t.slice(0, t.indexOf("."));

  for (const queryKey of PAGE_KEYS[kind] ?? []) {
    qc.invalidateQueries({ queryKey, predicate: notHeldByForm });
  }

  if (t.startsWith("session.")) {
    qc.invalidateQueries({ queryKey: queryKeys.allSessions });
    // A question opens as its session parks and goes as it resumes or ends.
    qc.invalidateQueries({ queryKey: queryKeys.pendingYields });
    // The sessions an open agent or toolset sheet lists.
    qc.invalidateQueries({
      predicate: (q) =>
        q.queryKey[0] === "platform" && q.queryKey[3] === "sessions",
    });
    if (wid) {
      qc.invalidateQueries({
        queryKey: queryKeys.sessions(wid),
        predicate: notGroupView,
      });
    }
    refreshGroupViews(qc);
    if (sid) {
      qc.invalidateQueries({
        queryKey: queryKeys.session(sid),
        predicate: notGroupView,
      });
      qc.invalidateQueries({ queryKey: queryKeys.sessionWaits(sid) });
    }
    return;
  }
  // Only this says that a turn has begun, which turns a row to running.
  if (t === "turn.started") {
    refreshGroupViews(qc);
    if (sid) {
      qc.invalidateQueries({
        queryKey: queryKeys.session(sid),
        predicate: notGroupView,
      });
    }
    return;
  }
  if (t === "wait.changed") {
    if (sid) qc.invalidateQueries({ queryKey: queryKeys.sessionWaits(sid) });
    return;
  }
  if (t.startsWith("approval.")) {
    qc.invalidateQueries({ queryKey: queryKeys.pendingYields });
    if (wid && sid) {
      qc.invalidateQueries({ queryKey: queryKeys.sessionGates(wid, sid) });
    }
    qc.invalidateQueries({ queryKey: queryKeys.allSessions });
    refreshGroupViews(qc);
    return;
  }
  if (t === "workspace.file_changed") {
    if (wid) qc.invalidateQueries({ queryKey: ["files", wid] });
    return;
  }
  if (t.startsWith("workspace.")) {
    qc.invalidateQueries({
      queryKey: queryKeys.workspaces,
      predicate: notGroupView,
    });
    // A tree shows workspace names and rights; a command run changes neither.
    if (!t.startsWith("workspace.exec_")) refreshGroupViews(qc);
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
      qc.invalidateQueries({
        queryKey: queryKeys.session(sid),
        predicate: notGroupView,
      });
    }
    return;
  }
  if (t.startsWith("llm_provider.")) {
    qc.invalidateQueries({ queryKey: queryKeys.providers });
    return;
  }
  if (t.startsWith("model_profile.")) {
    qc.invalidateQueries({ queryKey: queryKeys.profiles });
    return;
  }
  if (t.startsWith("collection.")) {
    qc.invalidateQueries({ queryKey: queryKeys.collections });
    return;
  }
  // A firing changes what a trigger row shows; its edits are not announced.
  if (t.startsWith("trigger.")) {
    qc.invalidateQueries({ queryKey: ["platform", "/triggers"] });
    return;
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

  function pause(): void {
    if (timer) clearTimeout(timer);
    es?.close();
    es = null;
    attempt = 0;
    wasDegraded = true;
    store().setStatus("paused");
  }

  function open(): void {
    if (closed || es) return;
    if (timer) clearTimeout(timer);
    // A retry that comes due while the tab is hidden opens nothing.
    if (isPageHidden()) {
      pause();
      return;
    }
    store().setStatus("connecting");
    const last = store().lastEventId;
    const target = last != null ? `${url}?after_id=${last}` : url;
    es = new EventSource(target, { withCredentials: true });

    es.addEventListener("ready", () => {
      attempt = 0;
      store().setStatus("live");
      if (wasDegraded) {
        // Back after an error or a hidden spell: sync anything missed.
        wasDegraded = false;
        void qc.invalidateQueries({
          refetchType: "active",
          predicate: notHeldByForm,
        });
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
      store().setStatus(
        isPageHidden() ? "paused" : attempt > 3 ? "offline" : "reconnecting",
      );
      timer = setTimeout(open, delay);
    };
  }

  const unwatch = watchVisibility(open, pause);

  return () => {
    closed = true;
    unwatch();
    if (timer) clearTimeout(timer);
    dropGroupRefresh(qc);
    es?.close();
    es = null;
    store().setStatus("idle");
  };
}

// false while the stream is live (SSE keeps data fresh) or paused (a hidden tab
// asks for nothing); baseMs only when degraded or offline, so polling comes back
// exactly when needed.
export function useFallbackPollMs(baseMs = 15_000): number | false {
  const status = useEventStreamStore((s) => s.status);
  return status === "live" || status === "paused" ? false : baseMs;
}

/** How often a list the server does not announce is read, live stream or not. */
export const UNANNOUNCED_POLL_MS = 30_000;

/** The refetch interval of the Platform list at `path`. */
export function useListPollMs(path: string): number | false {
  const fallback = useFallbackPollMs(UNANNOUNCED_POLL_MS);
  return listIsAnnounced(path) ? fallback : UNANNOUNCED_POLL_MS;
}
