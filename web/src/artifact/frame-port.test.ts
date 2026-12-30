import { afterEach, describe, expect, it, vi } from "vitest";
import { connectFrame, type PortHandlers } from "@/artifact/frame-port";

const postMessage = vi.fn();
const frame = { postMessage } as unknown as Window;
let close = () => {};

/** Connect a frame and answer the page's end of the port. */
function connected(handlers: PortHandlers): MessagePort {
  close = connectFrame(frame, handlers);
  return postMessage.mock.calls[0]?.[2][0];
}

function answerTo(port: MessagePort, request: unknown): Promise<unknown> {
  return new Promise((resolve) => {
    port.onmessage = (event) => resolve(event.data);
    port.postMessage(request);
  });
}

afterEach(() => {
  close();
  postMessage.mockClear();
});

describe("connectFrame", () => {
  it("gives the frame one port", () => {
    connected({});
    expect(postMessage).toHaveBeenCalledTimes(1);
    expect(postMessage).toHaveBeenCalledWith("primer-port", "*", [
      expect.anything(),
    ]);
  });

  it("answers with what the handler returns, at once or later", async () => {
    const port = connected({
      now: (data) => ({ got: data }),
      later: async (data) => `later ${data}`,
    });
    expect(await answerTo(port, { id: 1, type: "now", data: 7 })).toEqual({
      id: 1,
      type: "end",
      data: { got: 7 },
    });
    expect(await answerTo(port, { id: 2, type: "later", data: "x" })).toEqual({
      id: 2,
      type: "end",
      data: "later x",
    });
  });

  it("answers what a handler refuses with its words", async () => {
    const port = connected({
      no: () => {
        throw new Error("Not this one.");
      },
    });
    expect(await answerTo(port, { id: 1, type: "no" })).toEqual({
      id: 1,
      type: "error",
      message: "Not this one.",
    });
  });

  it.each(["nothing", "constructor"])("knows no request %s", async (type) => {
    expect(await answerTo(connected({}), { id: 1, type })).toMatchObject({
      id: 1,
      type: "error",
    });
  });

  it("ignores what is no request", async () => {
    const asked = vi.fn(() => "ok");
    const port = connected({ ask: asked });
    port.postMessage({ id: "one", type: "ask" });
    port.postMessage(null);
    // Messages arrive in order, so the first answer is the one to the last.
    expect(await answerTo(port, { id: 2, type: "ask" })).toMatchObject({
      id: 2,
    });
    expect(asked).toHaveBeenCalledTimes(1);
  });
});
