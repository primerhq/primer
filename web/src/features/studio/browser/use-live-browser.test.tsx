import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useLiveBrowser } from "./use-live-browser";

// ---- the WebSocket fake (the terminal test's shape) ---------------------------

const mocks = vi.hoisted(() => {
  const wsInstances: MockWebSocket[] = [];

  class MockWebSocket {
    static OPEN = 1;
    url: string;
    readyState = 0;
    sent: unknown[] = [];
    onopen: ((ev: unknown) => void) | null = null;
    onmessage: ((ev: { data: unknown }) => void) | null = null;
    onclose: ((ev: { code: number; reason: string }) => void) | null = null;
    constructor(url: string) {
      this.url = url;
      wsInstances.push(this);
    }
    send(data: unknown): void {
      this.sent.push(data);
    }
    close(): void {
      this.readyState = 3;
    }
  }

  return { MockWebSocket, wsInstances };
});

vi.stubGlobal("WebSocket", mocks.MockWebSocket);
const wsInstances = mocks.wsInstances;

// A message the hook would take, delivered as the socket would.
function deliver(
  sock: (typeof wsInstances)[number],
  message: Record<string, unknown>,
): void {
  act(() => {
    sock.onmessage?.({ data: JSON.stringify(message) });
  });
}

beforeEach(() => {
  wsInstances.length = 0;
  Object.defineProperty(navigator, "clipboard", {
    value: undefined,
    configurable: true,
  });
});

describe("useLiveBrowser", () => {
  it("connects the session's live socket", () => {
    renderHook(() => useLiveBrowser("sess-1"));
    expect(wsInstances).toHaveLength(1);
    expect(wsInstances[0]?.url).toContain("/v1/sessions/sess-1/browser/live");
  });

  it("takes state, frame and tabs, and empties frame and tabs when running goes false", () => {
    const { result } = renderHook(() => useLiveBrowser("sess-1"));
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");

    deliver(sock, {
      type: "state",
      running: true,
      control: "agent",
      may_control: true,
    });
    deliver(sock, { type: "frame", data: "abc", width: 800, height: 600 });
    deliver(sock, {
      type: "tabs",
      tabs: [{ id: "t-1", title: "Docs", url: "https://x.test", active: true }],
    });
    expect(result.current.state).toEqual({
      running: true,
      control: "agent",
      may_control: true,
    });
    expect(result.current.frame).toEqual({
      data: "abc",
      width: 800,
      height: 600,
    });
    expect(result.current.tabs).toEqual([
      { id: "t-1", title: "Docs", url: "https://x.test", active: true },
    ]);

    deliver(sock, {
      type: "state",
      running: false,
      control: "agent",
      may_control: false,
    });
    expect(result.current.frame).toBeNull();
    expect(result.current.tabs).toEqual([]);
  });

  it("ignores a message that does not parse", () => {
    const { result } = renderHook(() => useLiveBrowser("sess-1"));
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    act(() => {
      sock.onmessage?.({ data: "not json" });
    });
    expect(result.current.state).toBeNull();
  });

  it.each([
    [
      4403,
      "forbidden",
      "You need full access to this workspace to watch its browser.",
    ],
    [
      4403,
      "forbidden_origin",
      "This address is not the one primer knows itself by. Ask an admin to set its public address.",
    ],
    [1006, "", "Connection lost. This is usually transient."],
  ])("reads a %i close with reason '%s'", (code, reason, words) => {
    const { result } = renderHook(() => useLiveBrowser("sess-1"));
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    act(() => {
      sock.onclose?.({ code, reason });
    });
    expect(result.current.lost).toBe(words);
  });

  it("reconnect opens a second socket and a late message of the first changes nothing", async () => {
    const { result, rerender } = renderHook(() => useLiveBrowser("sess-1"));
    const first = wsInstances[0];
    if (first == null) throw new Error("no socket");
    act(() => {
      result.current.reconnect();
    });
    await waitFor(() => expect(wsInstances).toHaveLength(2));
    const second = wsInstances[1];
    if (second == null) throw new Error("no socket");

    deliver(second, {
      type: "state",
      running: true,
      control: "agent",
      may_control: false,
    });
    expect(result.current.state?.may_control).toBe(false);

    // The first socket was closed by the effect; its late events are ignored.
    expect(first.readyState).toBe(3);
    deliver(first, {
      type: "state",
      running: true,
      control: "agent",
      may_control: true,
    });
    expect(result.current.state?.may_control).toBe(false);
    rerender();
  });

  it("a copied with no clipboard sets the problem", () => {
    const { result } = renderHook(() => useLiveBrowser("sess-1"));
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    deliver(sock, { type: "copied", text: "hello" });
    expect(result.current.problem).toBe("Your browser did not allow the copy.");
  });

  it("send does nothing while the socket is not open", () => {
    const { result } = renderHook(() => useLiveBrowser("sess-1"));
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    act(() => {
      result.current.send({ type: "reload" });
    });
    expect(sock.sent).toHaveLength(0);
    sock.readyState = 1;
    act(() => {
      result.current.send({ type: "reload" });
    });
    expect(sock.sent).toEqual([JSON.stringify({ type: "reload" })]);
  });
});
