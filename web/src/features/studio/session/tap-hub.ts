// Workspace tap hub: exactly ONE EventSource per workspace id, ref-counted,
// fanned out to every consumer in a Studio view. This replaces the legacy
// triple-SSE pattern (the rail, the attention panel and the run view each
// opened their own connection to the same URL).
//
// Two consumption shapes:
//   - retainWorkspaceTap(wid, listener) fires `listener` per frame WITHOUT
//     re-rendering the caller (the session store routes frames here).
//   - The hub publishes connState to every session store of the workspace.
//
// The hub is deliberately a plain module singleton (not React context) so it
// works identically inside the Studio and on standalone pages, and no provider
// has to be threaded through the layout.
//
// Performance discipline (the 60fps streaming contract):
//   - O(1) bounded replay dedupe: a Set of "session_id:seq" keys plus a
//     fixed-size ring buffer (2000 slots, a write index, NEVER Array.shift).
//   - Zero 500-array copying on deltas: parsed frames route DIRECTLY to the
//     registered listeners and the session store; no rolling array is cloned
//     per token.
//   - Reconnect with exponential backoff (1s -> 30s) on a non-200 close.
//   - On (re)connect, a bounded catch-up (concurrency <= 4) for the retained
//     session stores of the workspace.
//   - A hidden tab holds no stream (api/visibility.ts); it resumes from the
//     cursor and the catch-up read when shown.
//
// retainTreeTap() opens the same kind of stream for a session and everything
// below it, in any workspace: a browser allows six connections to one server,
// so a tree must not take one per workspace.

import { isPageHidden, watchVisibility } from "@/api/visibility";
import {
  applyFrame,
  catchUpSession,
  catchUpSessionStatus,
  highWater,
  routeFrameToSessionStore,
  setWorkspaceConnState,
  storesForWorkspace,
  storeHasTranscriptReader,
  type ConnState,
  type SessionStoreHandle,
} from "./session-store";

export type TapFrameListener = (frame: Record<string, unknown>) => void;

// The dedupe ring is bounded so a reconnect that replays a long window does
// not grow memory without limit. Keys are remembered past the buffer's own
// window (a replay window longer than the buffer would otherwise re-deliver).
const DEDUPE_LIMIT = 2000;

// The resume cursor names at most this many sessions: it rides the request
// line, which a proxy caps (about 8 KB). Sessions an open transcript reads
// come first.
const MAX_CURSOR_STORES = 50;

// At most this many catch-up reads in flight after a reconnect.
const CATCHUP_CONCURRENCY = 4;

const BACKOFF_MIN_MS = 1000;
const BACKOFF_MAX_MS = 30_000;

// What one stream reads and where its frames go.
interface Feed {
  url: () => string;
  route: (frame: Record<string, unknown>) => void;
  onOpen: () => void;
  onConnState: (state: ConnState) => void;
}

interface Hub {
  feed: Feed;
  es: EventSource | null;
  refs: number;
  connState: ConnState;
  listeners: Set<TapFrameListener>;
  // Replay dedupe: the seen set + the ring buffer of keys (write index).
  seen: Set<string>;
  ring: string[];
  ringIndex: number;
  retryMs: number;
  retryTimer: ReturnType<typeof setTimeout> | null;
  unwatch: (() => void) | null;
}

const HUBS = new Map<string, Hub>();

function newHub(feed: Feed): Hub {
  return {
    feed,
    es: null,
    refs: 0,
    connState: "connecting",
    listeners: new Set(),
    seen: new Set(),
    ring: new Array<string>(DEDUPE_LIMIT).fill(""),
    ringIndex: 0,
    retryMs: 0,
    retryTimer: null,
    unwatch: null,
  };
}

function getHub(wid: string): Hub {
  const existing = HUBS.get(wid);
  if (existing) return existing;
  const hub = newHub({
    url: () => cursorUrl(wid),
    route: (frame) => routeFrameToSessionStore(wid, frame),
    onOpen: () => catchUpStores(wid),
    onConnState: (state) => setWorkspaceConnState(wid, state),
  });
  HUBS.set(wid, hub);
  return hub;
}

// O(1) duplicate check: only frames keyed by (session_id, seq) dedupe; a frame
// without both passes through. The ring buffer overwrites its oldest slot with
// a write index - never Array.shift (which copies the whole array).
function isDuplicateFrame(hub: Hub, ev: Record<string, unknown>): boolean {
  const sid = ev.session_id;
  const seq = ev.seq;
  if (sid == null || typeof seq !== "number") return false;
  const key = `${String(sid)}:${seq}`;
  if (hub.seen.has(key)) return true;
  hub.seen.add(key);
  // Evict the key the ring is about to overwrite (the oldest slot) BEFORE
  // writing the new key into that slot.
  const overwritten = hub.ring[hub.ringIndex];
  hub.ring[hub.ringIndex] = key;
  if (overwritten != null && overwritten !== "" && overwritten !== key) {
    hub.seen.delete(overwritten);
  }
  hub.ringIndex = (hub.ringIndex + 1) % DEDUPE_LIMIT;
  return false;
}

// Build the base64url resume cursor from the retained stores' high-water seqs.
// Sessions an open transcript reads come first; a session left out resumes from
// the catch-up read instead. Bare URL when no store is observed (the tap then
// starts each session at its high-water mark, live-from-connect).
function cursorUrl(wid: string): string {
  const base = `/v1/workspaces/${encodeURIComponent(wid)}/tap`;
  // Only RETAINED stores (a consumer holds them) contribute to the resume
  // cursor; a store nobody holds resumes from its REST seed when reopened.
  const stores = storesForWorkspace(wid).filter(
    (st) => st.refs > 0 && highWater(st) > 0,
  );
  if (stores.length === 0) return base;
  // Newest high-water first; an open transcript reader leads.
  stores.sort((a, b) => {
    const ra = storeHasTranscriptReader(a) ? 1 : 0;
    const rb = storeHasTranscriptReader(b) ? 1 : 0;
    return rb - ra || highWater(b) - highWater(a);
  });
  const seqs: Record<string, number> = {};
  for (const st of stores.slice(0, MAX_CURSOR_STORES)) {
    seqs[st.sid] = highWater(st);
  }
  const payload = { known_as_of: "1970-01-01T00:00:00+00:00", seqs };
  let b64: string;
  try {
    b64 = btoa(unescape(encodeURIComponent(JSON.stringify(payload))));
  } catch {
    return base;
  }
  const token = b64.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${base}?cursor=${encodeURIComponent(token)}`;
}

// At most this many concurrent catch-up reads, however many stores are live.
export function mapLimit<T>(
  items: T[],
  limit: number,
  fn: (item: T) => Promise<void> | void,
): Promise<void> {
  let index = 0;
  const workers: Array<Promise<void>> = [];
  const runNext = async (): Promise<void> => {
    while (index < items.length) {
      const current = index;
      index += 1;
      const item = items[current];
      if (item !== undefined) await fn(item);
    }
  };
  for (let i = 0; i < Math.min(limit, items.length); i += 1) {
    workers.push(runNext());
  }
  return Promise.all(workers).then(() => undefined);
}

// On (re)connect, re-read the REST tail for every RETAINED store so a tap that
// attached late backfills the gap instead of waiting for a page refresh. Only
// stores a transcript reads get the full catch-up; a status-only store gets its
// status from one tail read. At most CATCHUP_CONCURRENCY reads run at once.
function catchUpStores(wid: string): void {
  const live = storesForWorkspace(wid).filter((st) => st.refs > 0);
  void mapLimit(live, CATCHUP_CONCURRENCY, (store) =>
    storeHasTranscriptReader(store)
      ? catchUpSession(store)
      : catchUpSessionStatus(store),
  );
}

function setConnState(hub: Hub, state: ConnState): void {
  hub.connState = state;
  hub.feed.onConnState(state);
}

function closeEs(hub: Hub): void {
  if (hub.es != null) {
    try {
      hub.es.close();
    } catch {
      // no-op
    }
    hub.es = null;
  }
}

// Close the stream and drop a pending retry; the hub and its listeners stay.
function disconnect(hub: Hub): void {
  if (hub.retryTimer != null) {
    clearTimeout(hub.retryTimer);
    hub.retryTimer = null;
  }
  closeEs(hub);
}

function open(hub: Hub): void {
  // A retry that comes due while the tab is hidden opens nothing.
  if (hub.es != null || hub.refs <= 0 || isPageHidden()) return;
  let es: EventSource;
  try {
    es = new EventSource(hub.feed.url(), { withCredentials: true });
  } catch {
    setConnState(hub, "error");
    return;
  }
  hub.es = es;
  setConnState(hub, "connecting");

  es.onopen = () => {
    hub.retryMs = 0;
    setConnState(hub, "live");
    hub.feed.onOpen();
  };

  es.onmessage = (e: MessageEvent) => {
    let ev: Record<string, unknown>;
    try {
      ev = JSON.parse(e.data) as Record<string, unknown>;
    } catch {
      return;
    }
    if (!ev || typeof ev !== "object") return;
    // A replayed frame (same session_id + seq the hub already handled) changes
    // nothing: no listeners, no store route.
    if (isDuplicateFrame(hub, ev)) return;
    // Route DIRECTLY: listeners first, then the session store. No rolling
    // array is cloned per frame.
    for (const listener of Array.from(hub.listeners)) {
      try {
        listener(ev);
      } catch {
        // no-op
      }
    }
    hub.feed.route(ev);
  };

  es.onerror = () => {
    setConnState(hub, "error");
    // A non-200 answer (a proxy's 502 while the API restarts, the server's
    // 503) closes it for good (readyState 2): reopen it while anyone still
    // listens, backing off 1 s to 30 s.
    if (es.readyState === 2 && hub.es === es && hub.refs > 0) {
      closeEs(hub);
      const delay = hub.retryMs || BACKOFF_MIN_MS;
      hub.retryMs = Math.min(delay * 2, BACKOFF_MAX_MS);
      hub.retryTimer = setTimeout(() => {
        hub.retryTimer = null;
        if (hub.refs > 0) open(hub);
      }, delay);
    }
  };
}

// The first holder opens the stream, the last one closes it.
function hold(hub: Hub): void {
  hub.refs += 1;
  if (hub.refs === 1) {
    hub.unwatch = watchVisibility(
      () => open(hub),
      () => disconnect(hub),
    );
  }
}

function letGo(hub: Hub): void {
  hub.refs -= 1;
  if (hub.refs <= 0) {
    hub.unwatch?.();
    disconnect(hub);
  }
}

// Retain the workspace tap for one listener. Returns a release function. The
// EventSource opens on the first listener and closes + is discarded on the
// last.
export function retainWorkspaceTap(
  wid: string,
  listener: TapFrameListener,
): () => void {
  const hub = getHub(wid);
  hub.listeners.add(listener);
  hold(hub);
  let released = false;
  return () => {
    if (released) return;
    released = true;
    hub.listeners.delete(listener);
    letGo(hub);
    if (hub.refs <= 0) HUBS.delete(wid);
  };
}

export interface TreeFeed {
  /** The store of a session of the tree, or null when it is not drawn. */
  store: (sid: string) => SessionStoreHandle | null;
  /** The server now listens for this session: read what came before. */
  onJoined: (sid: string) => void;
}

// Retain the stream of a session and everything below it. It has no resume
// cursor: each connection names every session it listens for with `joined`.
// A frame that an open workspace's stream also carries is used once: the store
// drops a record by its seq and a delta by its frame_id.
export function retainTreeTap(rootSid: string, tree: TreeFeed): () => void {
  const hub = newHub({
    url: () => `/v1/sessions/${encodeURIComponent(rootSid)}/tap`,
    route: (frame) => {
      const sid = typeof frame.session_id === "string" ? frame.session_id : "";
      if (frame.class === "joined") {
        tree.onJoined(sid);
        return;
      }
      const store = tree.store(sid);
      if (store != null) applyFrame(store, frame);
    },
    onOpen: () => undefined,
    onConnState: () => undefined,
  });
  hold(hub);
  return () => letGo(hub);
}

// Test/introspection surface: how many live hubs (== EventSources) exist.
export function hubCount(): number {
  return HUBS.size;
}

// Current hub connState for a workspace, or null when no hub exists. Lets a
// store created AFTER the hub's onopen seed its connState correctly.
export function hubConnState(wid: string): ConnState | null {
  const hub = HUBS.get(wid);
  return hub != null ? hub.connState : null;
}
