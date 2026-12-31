// Everything a Multiplexed Chat reads: the sessions of the tree, one store per
// session (the same stores a session's own chat uses), and one live stream for
// all of them.
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useQueries, useQuery } from "@tanstack/react-query";
import { ApiError, apiGet } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import type { SessionDescendants } from "@/api/types";
import { readGates } from "../session/gates";
import type { GateInfo } from "../session/GateCard";
import type { SessionRow } from "../session/SessionHeader";
import {
  catchUpSession,
  getSessionStore,
  loadEarlierRecords,
  readEarlier,
  releaseSessionStore,
  retainSessionStore,
  seedSessionTail,
  syncSessionRow,
  useReadEarlier,
  type SessionStoreHandle,
} from "../session/session-store";
import { mapLimit, retainTreeTap } from "../session/tap-hub";
import {
  drawnRows,
  giveColours,
  laneOf,
  laneState,
  shortId,
  type Lane,
} from "./lanes";
import { mergeRows, type Merged } from "./merge";

// At most this many sessions are read at once while the view fills.
const READS_AT_ONCE = 4;

const readSession = (sid: string, signal: AbortSignal) =>
  apiGet<SessionRow>(`/sessions/${encodeURIComponent(sid)}`, { signal });

const isGone = (error: unknown): boolean =>
  error instanceof ApiError && error.status === 404;

function useLanes(wid: string, sid: string) {
  const session = useQuery({
    queryKey: queryKeys.session(sid),
    queryFn: ({ signal }) => readSession(sid, signal),
    retry: (count, error) => !isGone(error) && count < 2,
  });
  const tree = useQuery({
    queryKey: queryKeys.sessionDescendants(sid),
    queryFn: ({ signal }) =>
      apiGet<SessionDescendants>(
        `/sessions/${encodeURIComponent(sid)}/descendants`,
        { signal },
      ),
    refetchInterval: useFallbackPollMs(15_000),
  });

  const below = useMemo(() => drawnRows(tree.data?.items ?? []), [tree.data]);
  const [given, setGiven] = useState<ReadonlyMap<string, number>>(new Map());
  const colours = giveColours(given, below);
  if (colours !== given) setGiven(colours);

  const top = session.data;
  const lanes = useMemo<Lane[]>(() => {
    if (top === undefined) return [];
    return [
      {
        sid,
        wid,
        name: top.name || sid,
        shortId: shortId(sid),
        depth: 0,
        tone: null,
        state: laneState({
          status: top.status,
          session_state: top.session_state,
          needs_person: false,
        }),
      },
      ...below.map((row) => laneOf(row, colours.get(row.session_id) ?? null)),
    ];
  }, [top, below, colours, sid, wid]);
  return {
    session,
    tree: tree.data,
    treeFailed: tree.isError && tree.data === undefined,
    lanes,
    leftOut: (tree.data?.items.length ?? 0) - below.length,
  };
}

interface Held {
  store: SessionStoreHandle;
  read: boolean;
  joined: boolean;
}

// A newest page of history lines alone would place the session nowhere in the
// list, and its older ones would never be asked for.
const place = (store: SessionStoreHandle): Promise<void> =>
  readEarlier(() => {
    const unplaced = store.tailRead > 0 && store.recordsBySeq.length === 0;
    return unplaced && store.store.getState().hasOlder ? store : null;
  });

// A first read that failed is the person's to retry: a catch-up would read the
// log from its start instead.
const neverRead = (store: SessionStoreHandle): boolean =>
  store.tailRead === 0 && store.store.getState().readFailed !== null;

async function fill(one: Held): Promise<void> {
  const newest = await seedSessionTail(one.store);
  await place(one.store);
  one.read = true;
  // A session the server joined meanwhile is read on from the end of that page,
  // not of the store: the stream may be ahead, with lines missing in between.
  if (one.joined && !neverRead(one.store)) {
    await catchUpSession(one.store, newest ?? undefined);
  }
}

// Hold the stores of the lanes, fill the new ones, and keep the stream open.
function useFeed(sid: string, stores: SessionStoreHandle[]): void {
  const held = useRef(new Map<string, Held>());

  useEffect(() => {
    const wanted = new Set(stores.map((store) => store.sid));
    for (const [key, one] of held.current) {
      if (wanted.has(key)) continue;
      releaseSessionStore(one.store);
      held.current.delete(key);
    }
    const fresh: Held[] = [];
    for (const store of stores) {
      if (held.current.has(store.sid)) continue;
      retainSessionStore(store);
      const one = { store, read: false, joined: false };
      held.current.set(store.sid, one);
      fresh.push(one);
    }
    void mapLimit(fresh, READS_AT_ONCE, fill);
  }, [stores]);

  useEffect(() => {
    const all = held.current;
    const release = retainTreeTap(sid, {
      store: (id) => all.get(id)?.store ?? null,
      onJoined: (id) => {
        const one = all.get(id);
        if (one === undefined) return;
        one.joined = true;
        if (one.read && !neverRead(one.store)) void catchUpSession(one.store);
      },
    });
    return () => {
      release();
      for (const one of all.values()) releaseSessionStore(one.store);
      all.clear();
    };
  }, [sid]);
}

// The live fields of every session that has not ended, as its own chat reads
// them; an ended one needs only that said.
function useLiveRows(lanes: Lane[]): void {
  const awake = lanes.filter((lane) => lane.state !== "done");
  const rows = useQueries({
    queries: awake.map((lane) => ({
      queryKey: queryKeys.session(lane.sid),
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        readSession(lane.sid, signal),
    })),
    combine: (results) => results.map((result) => result.data),
  });
  useEffect(() => {
    for (const row of rows) {
      if (row?.id == null) continue;
      syncSessionRow(getSessionStore(row.workspace_id, row.id), row);
    }
  }, [rows]);
  useEffect(() => {
    for (const lane of lanes) {
      if (lane.state !== "done") continue;
      syncSessionRow(getSessionStore(lane.wid, lane.sid), {
        status: "ended",
        turn_status: "idle",
      });
    }
  }, [lanes]);
}

function mergeStores(lanes: Lane[], stores: SessionStoreHandle[]): Merged {
  return mergeRows(
    lanes.flatMap((lane, i) => {
      const store = stores[i];
      if (store === undefined) return [];
      const { completedItems, hasOlder } = store.store.getState();
      const loadedFrom = store.recordsBySeq[0]?.createdAt ?? null;
      return [
        {
          lane,
          items: completedItems,
          loadedFrom: hasOlder ? loadedFrom : null,
        },
      ];
    }),
  );
}

// The merged list. It changes with a finished record, never with a word that
// streams in.
function useMerged(lanes: Lane[], stores: SessionStoreHandle[]): Merged {
  const subscribe = useCallback(
    (notify: () => void) => {
      const offs = stores.map((store) =>
        store.store.subscribe((now, was) => {
          if (
            now.durableVersion !== was.durableVersion ||
            now.hasOlder !== was.hasOlder ||
            now.readFailed !== was.readFailed
          ) {
            notify();
          }
        }),
      );
      return () => {
        for (const off of offs) off();
      };
    },
    [stores],
  );
  const version = useSyncExternalStore(subscribe, () =>
    stores
      .map(({ store }) => {
        const { durableVersion, hasOlder, readFailed } = store.getState();
        return `${durableVersion}${hasOlder ? "+" : ""}${readFailed ?? ""}`;
      })
      .join(),
  );
  // biome-ignore lint/correctness/useExhaustiveDependencies: `version` stands for what the stores hold
  return useMemo(() => mergeStores(lanes, stores), [lanes, stores, version]);
}

export interface LaneGate {
  lane: Lane;
  gate: GateInfo;
}

// What waits for the person, in any session: the top one is always asked, a
// child when its row says so.
function useGates(lanes: Lane[]): LaneGate[] {
  const asking = lanes.filter(
    (lane) => lane.depth === 0 || lane.state === "needs you",
  );
  const lists = useQueries({
    queries: asking.map((lane) => ({
      queryKey: queryKeys.sessionGates(lane.wid, lane.sid),
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        readGates(lane.wid, lane.sid, signal),
      refetchInterval: 15_000,
    })),
    combine: (results) => results.map((result) => result.data ?? []),
  });
  return asking.flatMap((lane, i) =>
    (lists[i] ?? []).map((gate) => ({ lane, gate })),
  );
}

export function useTreeSessions(wid: string, sid: string) {
  const { session, lanes, ...below } = useLanes(wid, sid);
  // The lanes change with every state; the stores only with the sessions.
  const ids = lanes.map((lane) => `${lane.wid}/${lane.sid}`).join();
  // biome-ignore lint/correctness/useExhaustiveDependencies: `ids` stands for the sessions in `lanes`
  const stores = useMemo(
    () => lanes.map((lane) => getSessionStore(lane.wid, lane.sid)),
    [ids],
  );
  useFeed(sid, stores);
  useLiveRows(lanes);
  const merged = useMerged(lanes, stores);
  const gates = useGates(lanes);

  // One press shows something older: a page of the session that holds the list
  // back, then of the next one, until a row is added.
  const readMore = useReadEarlier();
  const loadEarlier = (): Promise<void> => {
    const had = mergeStores(lanes, stores).rows.length;
    return readMore(() => {
      const now = mergeStores(lanes, stores);
      if (now.rows.length > had) return null;
      return stores.find((one) => one.sid === now.limiting) ?? null;
    });
  };

  // The sessions whose log could not be read, to be said and tried again.
  const unread = lanes.flatMap((lane, i) => {
    const store = stores[i];
    const failed = store?.store.getState().readFailed;
    if (!store || !failed) return [];
    const again = failed === "newest" ? seedSessionTail : loadEarlierRecords;
    const retry = (): void => void again(store).then(() => place(store));
    return [{ lane, first: failed === "newest", retry }];
  });

  return {
    session: session.data,
    gone: isGone(session.error),
    failed: session.isError,
    ...below,
    lanes: lanes.map((lane) =>
      gates.some((one) => one.lane.sid === lane.sid)
        ? { ...lane, state: "needs you" as const }
        : lane,
    ),
    merged,
    gates,
    unread,
    loadEarlier,
  };
}
