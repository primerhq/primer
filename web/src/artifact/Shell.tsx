import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { ApprovalPopup } from "@/artifact/ApprovalPopup";
import { Bar } from "@/artifact/Bar";
import { PageCalls, type Question } from "@/artifact/calls";
import { connectFrame } from "@/artifact/frame-port";
import {
  PermissionPrompt,
  SignInPrompt,
  useSoon,
} from "@/artifact/PermissionPrompt";
import { PageRuns } from "@/artifact/runs";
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
  viewer: string | null;
  level: "read" | "full" | "owner";
}

function goToSignIn(path: string) {
  const here = `${path}${window.location.search}${window.location.hash}`;
  window.location.replace(`/console/?return_to=${encodeURIComponent(here)}`);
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
    goToSignIn(path);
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

/** What is asked about once: a site, or one email address with all it carries. */
const askedAbout = (url: URL) =>
  url.protocol === "mailto:" ? url.href : url.host;

/**
 * Whether an address leads to one of a page's own files, which open in their frame only: in a tab of its own a page could go to any
 * site. Under any name this server may have, also by way of the sign-in page, and written in whatever way either still understands.
 */
function leadsToPageFile(url: URL) {
  let address = url.href;
  for (let time = 0; time < 3; time++)
    address = address.replace(/%[0-7][0-9a-f]/gi, (code) =>
      String.fromCharCode(Number.parseInt(code.slice(1), 16)),
    );
  return /[\\/]_content[\\/]/.test(address);
}

function leaveTo(url: URL) {
  if (url.protocol === "mailto:") window.location.href = url.href;
  else window.open(url.href, "_blank", "noopener,noreferrer");
}

/** The question before another site opens. */
function OtherSitePrompt({
  url,
  onAnswer,
}: {
  url: URL;
  onAnswer: (open: boolean) => void;
}) {
  const ready = useSoon();
  const mail = url.protocol === "mailto:";
  return (
    <Dialog
      open
      onOpenChange={() => onAnswer(false)}
      className="break-words"
      title={mail ? "Write an email?" : `Open ${url.host}?`}
      description="This page wants to open an address outside of it. The address itself can carry what you typed in the page. You are not asked about it again until you reload."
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

const NOTES = {
  /** In the place of a question that went away while the viewer had it before them. */
  withdrawn: {
    title: "You are not asked this any more",
    description:
      "The page took its question back, or somebody answered it elsewhere.",
  },
  "not-taken-back": {
    title: "The page is stopped for now",
    description:
      "primer could not take back what you allow it, so it can go on when it is opened again. Take it back with the shield at the top.",
  },
};

function Note({
  kind,
  onClose,
  onStop,
}: {
  kind: keyof typeof NOTES;
  onClose: () => void;
  onStop?: () => void;
}) {
  return (
    <Dialog open onOpenChange={onClose} {...NOTES[kind]}>
      <div className="mt-4 flex justify-end gap-2">
        {onStop ? (
          <Button
            variant="ghost"
            onClick={() => {
              onClose();
              onStop();
            }}
          >
            Stop this page
          </Button>
        ) : null}
        <Button variant="ghost" onClick={onClose}>
          Close
        </Button>
      </div>
    </Dialog>
  );
}

type AnyQuestion =
  Question | { kind: "other-site"; url: URL } | { kind: keyof typeof NOTES };

interface Asked {
  number: number;
  question: AnyQuestion;
  answer: (yes: boolean) => void;
}

/**
 * Everything the viewer is asked for the page, one after the other. Never two at once, and none in the place of one that went away by
 * itself: a click on one could land on another.
 */
function useQuestions() {
  const [waiting, setWaiting] = useState<Asked[]>([]);
  /** After a no, and after a call that went away or that somebody else decides: the page may go on with them. */
  const [wayOut, setWayOut] = useState(false);
  const open = useRef<Asked[]>([]);
  const number = useRef(0);
  const ask = useCallback((question: AnyQuestion, gone?: AbortSignal) => {
    const show = (next: Asked[]) => {
      open.current = next;
      setWaiting(next);
    };
    return new Promise<boolean>((resolve) => {
      if (gone?.aborted) return resolve(false);
      const mine = number.current++;
      const leave = () =>
        show(open.current.filter((asked) => asked.number !== mine));
      const isCall = question.kind === "approval";
      const answer = (yes: boolean) => {
        leave();
        if (isCall && !yes) setWayOut(true);
        resolve(yes);
      };
      gone?.addEventListener("abort", () => {
        const at = open.current.findIndex((asked) => asked.number === mine);
        if (at < 0) return; // answered before
        if (isCall) setWayOut(true);
        if (isCall && question.approval.others === null && at === 0)
          show([
            { number: mine, question: { kind: "withdrawn" }, answer: leave },
            ...open.current.slice(1),
          ]);
        else leave();
        resolve(false);
      });
      show([...open.current, { number: mine, question, answer }]);
    });
  }, []);
  const asking = useCallback(() => open.current.length > 0, []);
  const rejectAll = useCallback(() => {
    for (const { question, answer } of open.current)
      if (question.kind === "approval") answer(false);
  }, []);
  return { ask, asking, asked: waiting[0], wayOut, rejectAll };
}

function AskedPrompt({
  asked: { question, answer },
  opened,
  path,
  onStop,
}: {
  asked: Asked;
  opened: OpenedArtifact;
  path: string;
  onStop?: () => void;
}) {
  switch (question.kind) {
    case "permission":
      return (
        <PermissionPrompt
          title={opened.title}
          author={opened.author}
          missing={question.missing}
          onAnswer={answer}
        />
      );
    case "sign-in":
      return (
        <SignInPrompt
          title={opened.title}
          onAnswer={(yes) => {
            if (yes) goToSignIn(path);
            answer(yes);
          }}
        />
      );
    case "approval":
      return (
        <ApprovalPopup
          title={opened.title}
          approval={question.approval}
          onAnswer={answer}
          onStop={onStop}
        />
      );
    case "other-site":
      return <OtherSitePrompt url={question.url} onAnswer={answer} />;
    case "withdrawn":
      return (
        <Note kind="withdrawn" onClose={() => answer(false)} onStop={onStop} />
      );
    case "not-taken-back":
      return <Note kind="not-taken-back" onClose={() => answer(false)} />;
  }
}

/** Opens an address outside the page, once the viewer said yes to it. */
function useOtherSites({ ask, asking }: ReturnType<typeof useQuestions>) {
  const allowed = useRef(new Set<string>());
  return useCallback(
    (address: unknown) => {
      const url =
        typeof address === "string" && URL.canParse(address)
          ? new URL(address)
          : null;
      if (
        !url ||
        !["http:", "https:", "mailto:"].includes(url.protocol) ||
        leadsToPageFile(url)
      )
        throw new Error("This address cannot be opened.");
      // Without a click just now it is the page that wants to leave, not the person.
      if (!navigator.userActivation?.isActive || asking())
        throw new Error("Another site opens on a click, one at a time.");
      if (allowed.current.has(askedAbout(url))) {
        leaveTo(url);
        return;
      }
      void ask({ kind: "other-site", url }).then((yes) => {
        if (!yes) return;
        allowed.current.add(askedAbout(url));
        leaveTo(url);
      });
    },
    [ask, asking],
  );
}

/** The addresses of a page's files are good for a day. */
const OLD_MS = 23 * 60 * 60 * 1000;

/** Whether there is something newer to load, looked up when the viewer comes back to the tab. `onLive` takes it from elsewhere. */
function useOutdated(path: string, version: number | null) {
  const [outdated, setOutdated] = useState(false);
  const onLive = useCallback(
    (live: number | null) => {
      if (version !== null && live !== null && live !== version)
        setOutdated(true);
    },
    [version],
  );
  useEffect(() => {
    const openedAt = Date.now();
    let looked = openedAt;
    const back = () => {
      const now = Date.now();
      if (document.visibilityState !== "visible" || now - looked < 60_000)
        return;
      looked = now;
      if (now - openedAt > OLD_MS) setOutdated(true);
      fetch(`/a/_open/${path.slice("/a/".length)}`, { cache: "no-store" })
        .then((answer) => (answer.ok ? answer.json() : null))
        .then((page: OpenedArtifact | null) => page && onLive(page.version))
        .catch(() => {}); // offline: looked up again the next time
    };
    document.addEventListener("visibilitychange", back);
    return () => document.removeEventListener("visibilitychange", back);
  }, [path, onLive]);
  return { outdated, onLive };
}

function PageFrame({
  opened,
  calls,
  runs,
  openSite,
}: {
  opened: OpenedArtifact;
  calls: PageCalls;
  runs: PageRuns;
  openSite: (address: unknown) => void;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  const { viewer } = opened;

  // Together with the frame: its first message can come before an ordinary effect has run.
  useLayoutEffect(() => {
    let close = () => {};
    // Each document that loads primer.js asks for a port of its own; the one of the document before is closed.
    const greeted = (event: MessageEvent) => {
      const page = frame.current?.contentWindow;
      if (!page || event.source !== page || event.data !== "primer-hello")
        return;
      close();
      close = connectFrame(page, {
        viewer: () => ({ name: viewer }),
        open: openSite,
        fetch: calls.fetch,
        allow: calls.allow,
        tool: runs.tool,
        run: runs.run,
        "run-send": runs.send,
        "run-answer": runs.answer,
        "run-stop": runs.stop,
      });
    };
    window.addEventListener("message", greeted);
    return () => {
      window.removeEventListener("message", greeted);
      close();
    };
  }, [viewer, openSite, calls, runs]);

  return (
    <iframe
      ref={frame}
      title={opened.title}
      src={opened.content_url}
      sandbox="allow-scripts allow-forms allow-modals allow-downloads"
      referrerPolicy="no-referrer"
      className="min-h-0 w-full flex-1 border-0 bg-white"
    />
  );
}

function OpenedPage({
  path,
  opened,
}: {
  path: string;
  opened: OpenedArtifact;
}) {
  const { outdated, onLive } = useOutdated(path, opened.version);
  const questions = useQuestions();
  const { ask, asked, wayOut, rejectAll } = questions;
  const openSite = useOtherSites(questions);
  const calls = useMemo(
    () => new PageCalls(opened, ask, onLive),
    [opened, ask, onLive],
  );
  const runs = useMemo(
    () => new PageRuns(opened.id, calls, ask),
    [opened.id, calls, ask],
  );
  const stop = () => {
    rejectAll();
    calls.takeBack().catch(() => ask({ kind: "not-taken-back" }));
  };
  return (
    <div className="flex h-dvh flex-col bg-bg">
      <Bar opened={opened} calls={calls} outdated={outdated} />
      <PageFrame
        opened={opened}
        calls={calls}
        runs={runs}
        openSite={openSite}
      />
      {asked ? (
        <AskedPrompt
          key={asked.number}
          asked={asked}
          opened={opened}
          path={path}
          onStop={wayOut ? stop : undefined}
        />
      ) : null}
    </div>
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
  return <OpenedPage path={path} opened={opened} />;
}
