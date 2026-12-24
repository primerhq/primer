// Stand-ins for EventSource and for the page's visibility, for the stream tests.

type Handler = (e: MessageEvent) => void;

export class FakeEventSource {
  static opened: FakeEventSource[] = [];
  readyState = 0;
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: Handler | null = null;
  onerror: (() => void) | null = null;
  private handlers: Record<string, Handler[]> = {};

  constructor(public url: string) {
    FakeEventSource.opened.push(this);
  }

  addEventListener(type: string, fn: Handler) {
    this.handlers[type] = [...(this.handlers[type] ?? []), fn];
  }

  emit(type: string, data: unknown = {}) {
    const message = { data: JSON.stringify(data) } as MessageEvent;
    for (const fn of this.handlers[type] ?? []) fn(message);
  }

  close() {
    this.closed = true;
    this.readyState = 2;
  }
}

export function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => state,
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

export function resetVisibility() {
  Reflect.deleteProperty(document, "visibilityState");
}
