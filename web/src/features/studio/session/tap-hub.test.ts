import { HIDDEN_GRACE_MS } from "@/api/visibility";
import { retainWorkspaceTap } from "@/features/studio/session/tap-hub";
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
