// The frame's side of the channel: draws the block it is sent, and says when it
// stands, how tall it is, and what went wrong.
import * as React from "react";
import { type ReactNode, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { compile } from "./compile";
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
      const Block = compile(source, SCOPE, { react: React });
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
  port.onmessage = ({ data }: MessageEvent<ToFrame>) => {
    document.documentElement.dataset.theme = data.theme;
    if (data.type === "source") draw(data.source);
  };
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
