export type PortHandler = (data: unknown) => unknown | Promise<unknown>;
export type PortHandlers = Record<string, PortHandler>;

/** Give the page that just loaded in `frame` a port of its own. Returns what closes it. */
export function connectFrame(
  frame: Window,
  handlers: PortHandlers,
): () => void {
  const channel = new MessageChannel();
  channel.port1.onmessage = (event: MessageEvent) => {
    void serve(channel.port1, event.data, handlers);
  };
  // The frame has no origin to name; only our own content can be in it,
  // see the policy.
  frame.postMessage("primer-port", "*", [channel.port2]);
  return () => channel.port1.close();
}

async function serve(
  port: MessagePort,
  raw: unknown,
  handlers: PortHandlers,
): Promise<void> {
  if (typeof raw !== "object" || raw === null) return;
  const { id, type, data } = raw as {
    id?: unknown;
    type?: unknown;
    data?: unknown;
  };
  if (typeof id !== "number" || typeof type !== "string") return;
  // Own-property lookup only: a page must not reach prototype members
  // like "toString" by naming them as request types.
  const handler = Object.hasOwn(handlers, type) ? handlers[type] : undefined;
  if (!handler) {
    port.postMessage({
      id,
      type: "error",
      message: "primer does not know this request.",
    });
    return;
  }
  try {
    const result = await handler(data);
    port.postMessage({ id, type: "end", data: result });
  } catch (error: unknown) {
    port.postMessage({
      id,
      type: "error",
      message: error instanceof Error ? error.message : "It did not work.",
    });
  }
}
