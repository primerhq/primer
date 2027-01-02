// The frame's side of the channel: draws the block it is sent, and says when it
// stands, how tall it is, and what went wrong.
import { type ReactNode, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { compile } from "./compile";
import { MODULES } from "./mdx";
import { CONNECT, type FromFrame, type ToFrame } from "./protocol";
import { SCOPE } from "./scope";

// The effects of the block run before this one, so a block that loops in an
// effect never says it is ready.
function Drawn({ children, done }: { children: ReactNode; done: () => void }) {
  useEffect(() => {
    const timer = setTimeout(done);
    return () => clearTimeout(timer);
  }, [done]);
  return children;
}

// The console lets the frame go nowhere else: a link would only replace what it
// shows by the browser's refusal.
function stay(): void {
  document.addEventListener(
    "click",
    (event) => {
      const link = (event.target as Element).closest("a[href]");
      if (link && !link.getAttribute("href")?.startsWith("#"))
        event.preventDefault();
    },
    true,
  );
}

function serve(port: MessagePort, root: HTMLElement): void {
  const say = (message: FromFrame): void => port.postMessage(message);
  const failed = (error: unknown): void =>
    say({
      type: "error",
      message: error instanceof Error ? error.message : String(error),
    });
  // An event without an error is the browser talking (a ResizeObserver loop).
  window.addEventListener("error", (e) => {
    if (e.error != null) failed(e.error);
  });
  window.addEventListener("unhandledrejection", (e) => failed(e.reason));
  const draw = (source: string): void => {
    try {
      const Block = compile(source, SCOPE, MODULES);
      new ResizeObserver(() =>
        say({ type: "size", height: root.getBoundingClientRect().height }),
      ).observe(root);
      createRoot(root, { onUncaughtError: failed }).render(
        <Drawn done={() => say({ type: "ready" })}>
          <Block />
        </Drawn>,
      );
    } catch (error) {
      failed(error);
    }
  };
  // The page takes the place of this document, and keeps the policy it came with.
  const show = (source: string): void => {
    document.open();
    document.write(source);
    document.close();
    stay();
    setTimeout(() => say({ type: "ready" }));
  };
  port.onmessage = ({ data }: MessageEvent<ToFrame>) => {
    document.documentElement.dataset.theme = data.theme;
    if (data.type !== "source") return;
    if (data.html) show(data.source);
    else draw(data.source);
  };
  stay();
}

/** Waits for the console to hand over the port, once. */
export function listen(root: HTMLElement): void {
  const hello = (event: MessageEvent): void => {
    const port = event.ports[0];
    if (event.source !== window.parent || event.data !== CONNECT || !port)
      return;
    window.removeEventListener("message", hello);
    serve(port, root);
  };
  window.addEventListener("message", hello);
}
