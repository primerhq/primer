import { HIDDEN_GRACE_MS } from "@/api/visibility";
import { getSessionStore } from "@/features/studio/session/session-store";
import {
  retainTreeTap,
  retainWorkspaceTap,
} from "@/features/studio/session/tap-hub";
import { FakeEventSource, resetVisibility, setVisibility } from "@/test/stream";

describe("the workspace tap in a hidden tab", () => {
  let release: () => void = () => undefined;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("EventSource", FakeEventSource);
    FakeEventSource.opened = [];
  });

  afterEach(() => {
    release();
    resetVisibility();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  const stream = (n: number) => FakeEventSource.opened[n] as FakeEventSource;

  test("closes after the grace time and reopens when shown", () => {
    release = retainWorkspaceTap("w1", () => undefined);
    setVisibility("hidden");
    vi.advanceTimersByTime(HIDDEN_GRACE_MS - 1);
    expect(stream(0).closed).toBe(false);
    vi.advanceTimersByTime(1);
    expect(stream(0).closed).toBe(true);
    setVisibility("visible");
    expect(FakeEventSource.opened).toHaveLength(2);
  });

  test("opens only when a background page is shown", () => {
    setVisibility("hidden");
    release = retainWorkspaceTap("w1", () => undefined);
    expect(FakeEventSource.opened).toHaveLength(0);
    setVisibility("visible");
    expect(FakeEventSource.opened).toHaveLength(1);
  });

  test("opens nothing when a retry comes due while hidden", () => {
    release = retainWorkspaceTap("w1", () => undefined);
    setVisibility("hidden");
    stream(0).readyState = 2;
    stream(0).onerror?.();
    vi.advanceTimersByTime(HIDDEN_GRACE_MS * 2);
    expect(FakeEventSource.opened).toHaveLength(1);
  });

  test("a released tap does not come back when the tab is shown", () => {
    release = retainWorkspaceTap("w1", () => undefined);
    release();
    setVisibility("hidden");
    setVisibility("visible");
    expect(FakeEventSource.opened).toHaveLength(1);
  });
});

describe("the stream of a session and everything below it", () => {
  let release: () => void = () => undefined;
  const onJoined = vi.fn();
  const child = getSessionStore("w-child", "s-child");

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("EventSource", FakeEventSource);
    FakeEventSource.opened = [];
    onJoined.mockReset();
    release = retainTreeTap("s-top", {
      store: (sid) => (sid === "s-child" ? child : null),
      onJoined,
    });
  });

  afterEach(() => {
    release();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  const stream = (n: number) => FakeEventSource.opened[n] as FakeEventSource;
  const send = (frame: Record<string, unknown>) =>
    stream(0).onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);

  test("is one connection for all of them", () => {
    expect(FakeEventSource.opened.map((es) => es.url)).toEqual([
      "/v1/sessions/s-top/tap",
    ]);
  });

  test("names a session it now hears, and feeds the sessions that are drawn", () => {
    send({ class: "joined", session_id: "s-child", workspace_id: "w-child" });
    expect(onJoined).toHaveBeenCalledExactlyOnceWith("s-child");
    for (const session_id of ["s-child", "s-unknown"]) {
      send({
        class: "text_delta",
        session_id,
        part_id: "p1",
        kind: "text",
        delta: "Hi",
        frame_id: session_id,
      });
    }
    vi.advanceTimersByTime(60);
    expect(child.store.getState().liveParts.map((part) => part.text)).toEqual([
      "Hi",
    ]);
  });

  test("comes back after the server closed it, and not once released", () => {
    stream(0).readyState = 2;
    stream(0).onerror?.();
    vi.advanceTimersByTime(1000);
    expect(FakeEventSource.opened).toHaveLength(2);
    release();
    expect(stream(1).closed).toBe(true);
  });
});
