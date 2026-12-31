// A `jsx live` block of an answer: the sealed frame that runs it and what stands
// around it. The console never compiles or evaluates the source itself.
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { fetchConsoleConfig } from "@/api/client";
import { Button } from "@/components/ui/Button";
import { cn } from "@/lib/cn";
import {
  CONNECT,
  MIN_HEIGHT,
  readMessage,
  type Theme,
  type ToFrame,
} from "@/live/protocol";
import { CodeBlock } from "./CodeBlock";

/** A longer source is shown as code. */
export const MAX_SOURCE = 50_000;

// Blocks that have not drawn yet, newest last. In localStorage, so that closing
// a frozen tab keeps the note.
export const NOTES = "primer.live.unfinished";
// Blocks that drew and are still on this tab's page. One that loops later
// freezes the tab, and the reload finds it here.
export const DRAWN = "primer.live.drawn";
// More than a page is likely to hold: a note pushed out is a block that starts again.
const KEPT = 1000;
// How often each block runs on this page now: its note is not a hang.
const running = new Map<string, number>();
// A block the virtual list draws again keeps the height it had.
const heights = new Map<string, number>();

/** FNV-1a: tells one source from another, nothing more. */
export function hashOf(source: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < source.length; i += 1) {
    hash = Math.imul(hash ^ source.charCodeAt(i), 0x01000193);
  }
  return `${source.length}.${(hash >>> 0).toString(36)}`;
}

type Store = "localStorage" | "sessionStorage";

// Storage that is off or holds something else holds no notes.
function notes(store: Store, key: string): string[] {
  try {
    const held: unknown = JSON.parse(window[store].getItem(key) ?? "[]");
    return Array.isArray(held) ? held.filter((h) => typeof h === "string") : [];
  } catch {
    return [];
  }
}

function keep(store: Store, key: string, hash: string, on: boolean): void {
  const others = notes(store, key).filter((h) => h !== hash);
  const next = on ? [...others, hash].slice(-KEPT) : others;
  try {
    window[store].setItem(key, JSON.stringify(next));
  } catch {
    // Off or full: a block that never lets go then starts again next time.
  }
}

function note(hash: string, stage: "starting" | "drawn" | "gone"): void {
  const step = { starting: 1, drawn: 0, gone: -1 }[stage];
  const left = (running.get(hash) ?? 0) + step;
  if (left > 0) running.set(hash, left);
  else running.delete(hash);
  // The same block may be on the page twice: the note goes with the last one.
  if (stage === "gone" && left > 0) return;
  keep("localStorage", NOTES, hash, stage === "starting");
  keep("sessionStorage", DRAWN, hash, stage === "drawn");
}

const unfinished = (hash: string): boolean =>
  !running.has(hash) &&
  (notes("localStorage", NOTES).includes(hash) ||
    notes("sessionStorage", DRAWN).includes(hash));

// A page that leaves in order was not frozen by a block. A frozen one never
// gets here, and keeps its notes.
window.addEventListener("pagehide", () => {
  try {
    sessionStorage.removeItem(DRAWN);
  } catch {
    // Storage that is off holds no notes.
  }
});

const themeNow = (): Theme =>
  document.documentElement.getAttribute("data-theme") === "light"
    ? "light"
    : "dark";

function Frame({
  url,
  source,
  hash,
  hidden,
  onError,
}: {
  url: string;
  source: string;
  hash: string;
  hidden: boolean;
  onError: (message: string) => void;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  const port = useRef<MessagePort | null>(null);
  const [height, setHeight] = useState(() => heights.get(hash) ?? MIN_HEIGHT);

  useEffect(() => {
    const theme = new MutationObserver(() => {
      const message: ToFrame = { type: "theme", theme: themeNow() };
      port.current?.postMessage(message);
    });
    theme.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
    return () => {
      theme.disconnect();
      if (!port.current) return;
      port.current.close();
      // Gone in good order: it was not the block that would not let go.
      note(hash, "gone");
    };
  }, [hash]);

  const connect = (): void => {
    const target = frame.current?.contentWindow;
    // Once: a frame that went elsewhere is told nothing more.
    if (port.current || !target) return;
    const channel = new MessageChannel();
    port.current = channel.port1;
    channel.port1.onmessage = (event) => {
      const message = readMessage(event.data);
      if (message === null) return;
      if (message.type === "size") {
        heights.set(hash, message.height);
        setHeight(message.height);
        return;
      }
      // A failed block may still loop until it is unmounted, so its note stays.
      if (message.type === "error") onError(message.message);
      else note(hash, "drawn");
    };
    // Before the block can run: if it never lets go, the note stays.
    note(hash, "starting");
    // The frame's origin is opaque, so no other target can be named.
    target.postMessage(CONNECT, "*", [channel.port2]);
    const message: ToFrame = { type: "source", source, theme: themeNow() };
    channel.port1.postMessage(message);
  };

  return (
    <iframe
      ref={frame}
      title="Live block"
      sandbox="allow-scripts allow-forms"
      src={url}
      onLoad={connect}
      style={{ height }}
      className={cn("block w-full border-0", hidden && "hidden")}
    />
  );
}

function Live({
  url,
  source,
  hash,
}: {
  url: string;
  source: string;
  hash: string;
}) {
  const [held, setHeld] = useState(() => unfinished(hash));
  const [error, setError] = useState<string | null>(null);
  const [code, setCode] = useState(false);
  const runs = !held && error === null;

  // An error from a later press or promise must not end the block for good.
  const runAgain = (): void => {
    setError(null);
    setCode(false);
  };

  return (
    <figure className="my-3 overflow-hidden rounded-md border border-border-subtle">
      <figcaption className="flex items-center justify-between gap-3 px-3 py-1 text-[12px] text-text-secondary">
        <span>
          {held
            ? "This did not finish the last time"
            : error === null
              ? "Live block"
              : "This block failed"}
        </span>
        {held ? (
          <Button size="sm" onClick={() => setHeld(false)}>
            Run
          </Button>
        ) : error !== null ? (
          <Button size="sm" onClick={runAgain}>
            Run again
          </Button>
        ) : (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => setCode((shown) => !shown)}
          >
            {code ? "Result" : "Code"}
          </Button>
        )}
      </figcaption>
      {error === null ? null : (
        <p
          role="alert"
          className="whitespace-pre-wrap border-t border-border-subtle px-3 py-2 text-[13px] text-danger"
        >
          {error}
        </p>
      )}
      {runs ? (
        <Frame
          url={url}
          source={source}
          hash={hash}
          hidden={code}
          onError={setError}
        />
      ) : null}
      {runs && !code ? null : (
        <div className="[&>div]:my-0 [&>div]:rounded-none [&>div]:border-x-0 [&>div]:border-b-0">
          <CodeBlock code={source} lang="jsx" />
        </div>
      )}
    </figure>
  );
}

/** Runs the block where the server has a frame for it; else shows its code. */
export function LiveBlock({ source }: { source: string }) {
  const config = useQuery({
    queryKey: ["console-config"],
    queryFn: () => fetchConsoleConfig(),
    staleTime: Number.POSITIVE_INFINITY,
  });
  const url = config.data?.live_frame;
  if (!url) return <CodeBlock code={source} lang="jsx" />;
  const hash = hashOf(source);
  return <Live key={hash} url={url} source={source} hash={hash} />;
}
