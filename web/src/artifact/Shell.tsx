import { useCallback, useEffect, useRef, useState } from "react";
import { Bar } from "@/artifact/Bar";
import { connectFrame } from "@/artifact/frame-port";
import { Banner } from "@/components/ui/Banner";
import { Button } from "@/components/ui/Button";
import { Dialog } from "@/components/ui/Dialog";
import { Skeleton } from "@/components/ui/Skeleton";

/** What `/a/_open/` answers. */
export interface OpenedArtifact {
  id: string;
  title: string;
  author: string | null;
  version: number | null;
  content_url: string;
  needs: unknown[];
  viewer: string | null;
  level: "read" | "full" | "owner";
}

async function openPage(
  path: string,
  signal: AbortSignal,
): Promise<OpenedArtifact | null> {
  let response: Response;
  try {
    response = await fetch(`/a/_open/${path.slice("/a/".length)}`, { signal });
  } catch {
    throw new Error("primer cannot be reached.");
  }
  if (response.status === 401) {
    const here = `${path}${window.location.search}${window.location.hash}`;
    window.location.replace(`/console/?return_to=${encodeURIComponent(here)}`);
    return null;
  }
  const answer = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      typeof answer?.detail === "string"
        ? answer.detail
        : "This page could not be opened.",
    );
  }
  return answer as OpenedArtifact;
}

/**
 * From here on the frame shows this page only. A page can come across the address of another one and go there, and that one would
 * then be handed this page's port.
 */
function keepFrameTo(contentUrl: string) {
  const files = contentUrl.split("/", 4).join("/");
  const rule = document.createElement("meta");
  rule.httpEquiv = "Content-Security-Policy";
  rule.content = `frame-src ${window.location.host}${files}/`;
  document.head.append(rule);
}

function useOpened(path: string) {
  const [opened, setOpened] = useState<OpenedArtifact | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  useEffect(() => {
    const leaving = new AbortController();
    openPage(path, leaving.signal).then(
      (page) => {
        if (leaving.signal.aborted || !page) return;
        keepFrameTo(page.content_url);
        setOpened(page);
      },
      (error: Error) => {
        if (!leaving.signal.aborted) setFailure(error.message);
      },
    );
    return () => leaving.abort();
  }, [path]);
  return { opened, failure };
}

/** The site of an address: what is asked about once. An email address has no host and stands for itself. */
const siteOf = (url: URL) => url.host || url.pathname;

/**
 * Whether an address is one of a page's own files, which open in their frame only: in a tab of its own a page could go to any site.
 * Written in whatever way the server would still understand, and under any of the names it may have.
 */
function isPageFile(url: URL) {
  const path = url.pathname.replace(/%[0-7][0-9a-f]/gi, (code) =>
    String.fromCharCode(Number.parseInt(code.slice(1), 16)),
  );
  return /^\/+a\/+_content\//.test(path);
}

function leaveTo(url: URL) {
  if (url.protocol === "mailto:") window.location.href = url.href;
  else window.open(url.href, "_blank", "noopener,noreferrer");
}

/** The question before another site opens. "Open" waits a moment, so a click meant for the page does not land on it. */
function Question({
  url,
  onAnswer,
}: {
  url: URL;
  onAnswer: (open: boolean) => void;
}) {
  const [ready, setReady] = useState(false);
  useEffect(() => {
    const wait = window.setTimeout(() => setReady(true), 500);
    return () => window.clearTimeout(wait);
  }, []);
  return (
    <Dialog
      open
      onOpenChange={() => onAnswer(false)}
      title={`Open ${siteOf(url)}?`}
      description="This page wants to open an address outside of it. The address itself can carry what you typed in the page. You are not asked about this site again until you reload."
    >
      <p className="max-h-[40vh] overflow-y-auto break-all rounded-md border border-border-subtle bg-bg-2 p-2 text-[13px] text-text-secondary">
        {url.href}
      </p>
      <div className="mt-4 flex justify-end gap-2">
        <Button variant="ghost" onClick={() => onAnswer(false)}>
          Cancel
        </Button>
        <Button
          variant="primary"
          disabled={!ready}
          onClick={() => onAnswer(true)}
        >
          Open
        </Button>
      </div>
    </Dialog>
  );
}

/** Opening addresses outside the page: `ask` for one, and `question` to show while there is something to answer. */
function useOtherSites() {
  const [asked, setAsked] = useState<URL | null>(null);
  const asking = useRef(false);
  const allowed = useRef(new Set<string>());

  const ask = useCallback((address: unknown) => {
    const url =
      typeof address === "string" && URL.canParse(address)
        ? new URL(address)
        : null;
    if (
      !url ||
      !["http:", "https:", "mailto:"].includes(url.protocol) ||
      isPageFile(url)
    )
      throw new Error("This address cannot be opened.");
    // Without a click just now it is the page that wants to leave, not the person. And what a question asks about never changes.
    if (!navigator.userActivation?.isActive || asking.current)
      throw new Error("Another site opens on a click, one at a time.");
    if (allowed.current.has(siteOf(url))) {
      leaveTo(url);
      return;
    }
    asking.current = true;
    setAsked(url);
  }, []);

  const question = asked ? (
    <Question
      url={asked}
      onAnswer={(open) => {
        if (open) {
          allowed.current.add(siteOf(asked));
          leaveTo(asked);
        }
        asking.current = false;
        setAsked(null);
      }}
    />
  ) : null;

  return { ask, question };
}

function PageFrame({ opened }: { opened: OpenedArtifact }) {
  const frame = useRef<HTMLIFrameElement>(null);
  const { ask, question } = useOtherSites();
  const { viewer } = opened;

  useEffect(() => {
    let close = () => {};
    // Each document that loads primer.js asks for a port of its own; the one of the document before is closed.
    const greeted = (event: MessageEvent) => {
      const page = frame.current?.contentWindow;
      if (!page || event.source !== page || event.data !== "primer-hello")
        return;
      close();
      close = connectFrame(page, {
        viewer: () => ({ name: viewer }),
        open: ask,
      });
    };
    window.addEventListener("message", greeted);
    return () => {
      window.removeEventListener("message", greeted);
      close();
    };
  }, [viewer, ask]);

  return (
    <>
      <iframe
        ref={frame}
        title={opened.title}
        src={opened.content_url}
        sandbox="allow-scripts allow-forms allow-modals allow-downloads"
        referrerPolicy="no-referrer"
        className="min-h-0 w-full flex-1 border-0 bg-white"
      />
      {question}
    </>
  );
}

/** The page around an artifact: who made it, the artifact in its frame, and what the frame may only do by asking. */
export function Shell({ path }: { path: string }) {
  const { opened, failure } = useOpened(path);
  const title = failure ? "Page not opened" : opened?.title;
  useEffect(() => {
    if (title) document.title = title;
  }, [title]);

  if (failure)
    return (
      <main className="flex h-dvh items-center justify-center bg-bg p-4">
        <h1 className="sr-only">{title}</h1>
        <Banner tone="danger" onRetry={() => window.location.reload()}>
          {failure}
        </Banner>
      </main>
    );
  if (!opened)
    return (
      <div className="h-dvh bg-bg p-4" role="status">
        <span className="sr-only">Opening the page</span>
        <Skeleton className="h-full w-full" />
      </div>
    );
  return (
    <div className="flex h-dvh flex-col bg-bg">
      <Bar
        title={opened.title}
        author={opened.author}
        draft={opened.version === null}
      />
      <PageFrame opened={opened} />
    </div>
  );
}
