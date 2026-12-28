import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import {
  connectEventStream,
  invalidateQueriesForEvent,
  listIsAnnounced,
  type PlatformEvent,
  useEventStreamStore,
  useFallbackPollMs,
  useListPollMs,
} from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import { HIDDEN_GRACE_MS } from "@/api/visibility";
import { FakeEventSource, resetVisibility, setVisibility } from "@/test/stream";

function freshClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function invalidated(qc: QueryClient, key: readonly unknown[]): boolean {
  return qc.getQueryState(key)?.isInvalidated === true;
}

// The key useEntityPage gives a list.
const list = (path: string) => ["platform", path, "", 0, 50];

describe("invalidateQueriesForEvent", () => {
  const ids = { workspace_id: "w1", session_id: "s1" };
  const counts = ["platform", "collection-count", "c1"];

  test.each<[string, Partial<PlatformEvent>, (readonly unknown[])[]]>([
    [
      "session.ended",
      ids,
      [
        queryKeys.allSessions,
        queryKeys.sessions("w1"),
        queryKeys.session("s1"),
        queryKeys.sessionWaits("s1"),
        ["platform", "/agents", "a1", "sessions"],
        ["platform", "/toolsets", "t1", "sessions"],
        // A child elsewhere changes its parent's tree and counts.
        queryKeys.sessionTree("w2"),
        queryKeys.sessionDescendants("s2"),
      ],
    ],
    ["wait.changed", ids, [queryKeys.sessionWaits("s1")]],
    [
      "approval.requested",
      ids,
      [
        queryKeys.pendingYields,
        queryKeys.sessionGates("w1", "s1"),
        queryKeys.allSessions,
        queryKeys.sessionTree("w1"),
        queryKeys.sessionDescendants("s2"),
        ["system", "pending-yields"],
        ["platform", "/tool_approval/records", "pending", 0],
      ],
    ],
    [
      "turn.started",
      ids,
      [
        queryKeys.session("s1"),
        queryKeys.sessionTree("w2"),
        queryKeys.sessionDescendants("s2"),
      ],
    ],
    [
      "workspace.updated",
      ids,
      [
        queryKeys.workspaces,
        queryKeys.workspaceAccess("w1"),
        queryKeys.sessionTree("w1"),
      ],
    ],
    ["agent.created", {}, [queryKeys.agents, list("/agents")]],
    ["graph.updated", {}, [queryKeys.graphs, list("/graphs")]],
    ["graph.node_entered", ids, [queryKeys.graphs, queryKeys.session("s1")]],
    [
      "toolset.updated",
      {},
      [list("/toolsets"), ["platform", "/tools"], ["system", "mcp-available"]],
    ],
    [
      "collection.updated",
      {},
      [queryKeys.collections, list("/collections"), counts],
    ],
    ["collection.document_pushed", {}, [list("/collections"), counts]],
    ["document.deleted", {}, [list("/collections"), counts]],
    ["llm_provider.created", {}, [queryKeys.providers, list("/llm_providers")]],
    [
      "model_profile.updated",
      {},
      [queryKeys.profiles, list("/model_profiles")],
    ],
    [
      "embedding_provider.deleted",
      {},
      [list("/embedding_providers"), ["system", "embedding-providers"]],
    ],
    ["semantic_search_provider.created", {}, [list("/ssp"), ["system", "ssp"]]],
    [
      "trigger.fired",
      {},
      [
        ["platform", "/triggers"],
        ["platform", "/triggers", "channel"],
      ],
    ],
    ["canvas.event", ids, [["canvas", "s1"]]],
  ])("%s refreshes its keys", (eventType, extra, keys) => {
    vi.useFakeTimers();
    const qc = freshClient();
    for (const key of keys) qc.setQueryData(key, {});
    invalidateQueriesForEvent(qc, { id: 1, event_type: eventType, ...extra });
    // Trees and group counts follow up to a second later.
    vi.advanceTimersByTime(1000);
    expect(keys.filter((key) => !invalidated(qc, key))).toEqual([]);
  });

  afterEach(() => vi.useRealTimers());

  test("workspace.file_changed invalidates only the files tree", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.filesTree("w1", "/"), []);
    qc.setQueryData(queryKeys.workspaces, []);
    invalidateQueriesForEvent(qc, {
      id: 3,
      event_type: "workspace.file_changed",
      workspace_id: "w1",
    });
    expect(invalidated(qc, queryKeys.filesTree("w1", "/"))).toBe(true);
    expect(invalidated(qc, queryKeys.workspaces)).toBe(false);
  });

  test("a graph node does not refresh the graph list", () => {
    const qc = freshClient();
    qc.setQueryData(list("/graphs"), []);
    invalidateQueriesForEvent(qc, { id: 9, event_type: "graph.node_entered" });
    expect(invalidated(qc, list("/graphs"))).toBe(false);
  });

  test("the row an open edit form holds is not read again", async () => {
    const qc = freshClient();
    const row = ["platform", "/agents", "a1"];
    await qc.fetchQuery({
      queryKey: row,
      queryFn: () => ({}),
      meta: { heldByForm: true },
    });
    qc.setQueryData(list("/agents"), []);
    invalidateQueriesForEvent(qc, { id: 10, event_type: "agent.updated" });
    expect(invalidated(qc, list("/agents"))).toBe(true);
    expect(invalidated(qc, row)).toBe(false);
  });

  test("unmapped event types invalidate nothing", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.agents, []);
    invalidateQueriesForEvent(qc, { id: 11, event_type: "llm.called" });
    expect(invalidated(qc, queryKeys.agents)).toBe(false);
  });
});

describe("the session trees and group counts", () => {
  const tree = queryKeys.sessionTree("w1");
  const steered = (qc: QueryClient) =>
    invalidateQueriesForEvent(qc, {
      id: 1,
      event_type: "session.steered",
      workspace_id: "w1",
      session_id: "s1",
    });

  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  test("refresh once a second however many events arrive", () => {
    const qc = freshClient();
    qc.setQueryData(tree, {});
    steered(qc);
    vi.advanceTimersByTime(900);
    expect(invalidated(qc, tree)).toBe(false);
    steered(qc);
    vi.advanceTimersByTime(100);
    expect(invalidated(qc, tree)).toBe(true);
  });

  test("wait for a read still running, then read again", async () => {
    const qc = freshClient();
    const answers: ((rows: object) => void)[] = [];
    const signals: AbortSignal[] = [];
    const stop = new QueryObserver(qc, {
      queryKey: tree,
      queryFn: ({ signal }) => {
        signals.push(signal);
        return new Promise<object>((resolve) => answers.push(resolve));
      },
    }).subscribe(() => undefined);

    steered(qc);
    await vi.advanceTimersByTimeAsync(3000);
    expect(signals.map((signal) => signal.aborted)).toEqual([false]);
    answers[0]?.({});
    await vi.advanceTimersByTimeAsync(1000);
    expect(answers).toHaveLength(2);
    stop();
  });
});

test("every list the Platform and System pages read has an event or a poll", () => {
  const sources = import.meta.glob<string>(
    "../features/{platform,system}/**/*.{ts,tsx}",
    { query: "?raw", import: "default", eager: true },
  );
  const source = Object.entries(sources)
    .filter(([file]) => !file.includes(".test."))
    .map(([, text]) => text)
    .join("\n");
  const found = (pattern: RegExp) =>
    [...source.matchAll(pattern)].map((match) => match[1] as string);
  const entityPages = found(
    /useEntityPage(?:<[^(]*>)?\(\{\s*path:\s*"(\/[\w/-]+)"/g,
  );
  const tabs = found(/basePath:\s*"(\/[\w/-]+)"/g);
  const read = found(/queryKey:\s*\[\s*"platform",\s*"(\/[\w/-]+)"/g);
  const polled = new Set([
    ...entityPages,
    ...tabs,
    ...found(/useListPollMs\("(\/[\w/-]+)"\)/g),
  ]);
  const paths = [...new Set([...entityPages, ...tabs, ...read])];
  expect(paths.length).toBeGreaterThan(15);
  expect(
    paths.filter((path) => !listIsAnnounced(path) && !polled.has(path)),
  ).toEqual([]);
});

describe("a hidden tab", () => {
  let qc: QueryClient;
  let disconnect: () => void = () => undefined;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("EventSource", FakeEventSource);
    FakeEventSource.opened = [];
    useEventStreamStore.setState({ status: "idle", lastEventId: null });
    qc = freshClient();
    qc.setQueryData(queryKeys.agents, []);
  });

  afterEach(() => {
    disconnect();
    resetVisibility();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  const status = () => useEventStreamStore.getState().status;
  const stream = (n: number) => FakeEventSource.opened[n] as FakeEventSource;

  test("lets go after the grace time, and resumes and refreshes when shown", () => {
    disconnect = connectEventStream(qc);
    stream(0).emit("ready");
    stream(0).emit("event", { id: 7, event_type: "llm.called" });

    setVisibility("hidden");
    vi.advanceTimersByTime(HIDDEN_GRACE_MS - 1);
    expect(stream(0).closed).toBe(false);
    vi.advanceTimersByTime(1);
    expect(stream(0).closed).toBe(true);
    expect(status()).toBe("paused");

    setVisibility("visible");
    expect(stream(1).url).toBe("/v1/events/stream?after_id=7");
    expect(invalidated(qc, queryKeys.agents)).toBe(false);
    stream(1).emit("ready");
    expect(invalidated(qc, queryKeys.agents)).toBe(true);
    expect(status()).toBe("live");
  });

  test("takes a tree refresh that is still due with it", () => {
    const tree = queryKeys.sessionTree("w1");
    qc.setQueryData(tree, {});
    disconnect = connectEventStream(qc);
    stream(0).emit("event", { id: 1, event_type: "session.steered" });
    disconnect();
    vi.advanceTimersByTime(1000);
    expect(invalidated(qc, tree)).toBe(false);
  });

  test("keeps its stream through a quick look elsewhere", () => {
    disconnect = connectEventStream(qc);
    setVisibility("hidden");
    vi.advanceTimersByTime(HIDDEN_GRACE_MS / 2);
    setVisibility("visible");
    vi.advanceTimersByTime(HIDDEN_GRACE_MS);
    expect(FakeEventSource.opened).toHaveLength(1);
    expect(stream(0).closed).toBe(false);
  });

  test("does not connect a page that is opened in the background", () => {
    setVisibility("hidden");
    disconnect = connectEventStream(qc);
    expect(FakeEventSource.opened).toHaveLength(0);
    expect(status()).toBe("paused");
    setVisibility("visible");
    expect(FakeEventSource.opened).toHaveLength(1);
  });

  test("opens nothing when a retry comes due", () => {
    disconnect = connectEventStream(qc);
    stream(0).onerror?.();
    expect(status()).toBe("reconnecting");
    setVisibility("hidden");
    vi.advanceTimersByTime(HIDDEN_GRACE_MS * 2);
    expect(FakeEventSource.opened).toHaveLength(1);
    expect(status()).toBe("paused");
  });
});

describe("polling", () => {
  test.each<["live" | "paused" | "offline", number | false]>([
    ["live", false],
    ["paused", false],
    ["offline", 5000],
  ])("the fallback while %s is %s", (status, expected) => {
    useEventStreamStore.setState({ status });
    const { result } = renderHook(() => useFallbackPollMs(5000));
    expect(result.current).toBe(expected);
  });

  test("a list the server does not announce is read while live", () => {
    useEventStreamStore.setState({ status: "live" });
    const announced = renderHook(() => useListPollMs("/agents"));
    const unannounced = renderHook(() => useListPollMs("/channels"));
    expect(announced.result.current).toBe(false);
    expect(unannounced.result.current).toBe(30_000);
  });
});
