/** One request of the page while it runs. */
export interface PortCall {
  /** Aborted when the page gives up on the request, or is gone. */
  signal: AbortSignal;
  /** Send something before the answer; `moved` goes over without a copy. */
  part: (data: unknown, moved?: Transferable[]) => void;
}
export type PortHandler = (
  data: unknown,
  call: PortCall,
) => unknown | Promise<unknown>;
export type PortHandlers = Record<string, PortHandler>;

/** A failure the page can act on: what is wrong stands in `code`. */
export class PageError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly missing: unknown[] = [],
  ) {
    super(message);
  }
}

/** Give the page that just loaded in `frame` a port of its own. Returns what closes it. */
export function connectFrame(
  frame: Window,
  handlers: PortHandlers,
): () => void {
  const channel = new MessageChannel();
  const running = new Map<number, AbortController>();
  channel.port1.onmessage = (event: MessageEvent) => {
    void serve(channel.port1, event.data, handlers, running);
  };
  // The frame has no origin to name; only our own content can be in it,
  // see the policy.
  frame.postMessage("primer-port", "*", [channel.port2]);
  return () => {
    channel.port1.close();
    for (const call of running.values()) call.abort();
  };
}

async function serve(
  port: MessagePort,
  raw: unknown,
  handlers: PortHandlers,
  running: Map<number, AbortController>,
): Promise<void> {
  if (typeof raw !== "object" || raw === null) return;
  const { id, type, data } = raw as {
    id?: unknown;
    type?: unknown;
    data?: unknown;
  };
  if (typeof id !== "number" || typeof type !== "string") return;
  if (type === "abort") {
    running.get(id)?.abort();
    return;
  }
  if (running.has(id)) return;
  const call = new AbortController();
  running.set(id, call);
  try {
    // Own-property lookup only: a page must not reach prototype members
    // like "toString" by naming them as request types.
    const handler = Object.hasOwn(handlers, type) ? handlers[type] : undefined;
    if (!handler) throw new Error("primer does not know this request.");
    const result = await handler(data, {
      signal: call.signal,
      part: (piece, moved = []) =>
        port.postMessage({ id, type: "part", data: piece }, moved),
    });
    port.postMessage({ id, type: "end", data: result });
  } catch (error: unknown) {
    port.postMessage({
      id,
      type: "error",
      message: error instanceof Error ? error.message : "It did not work.",
      ...(error instanceof PageError
        ? { code: error.code, missing: error.missing }
        : {}),
    });
  } finally {
    running.delete(id);
  }
}
