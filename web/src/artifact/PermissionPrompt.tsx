import { useEffect, useState } from "react";
import type { Need } from "@/artifact/calls";
import { NeedList, onlyReads } from "@/artifact/NeedList";
import { Banner } from "@/components/ui/Banner";
import { Button } from "@/components/ui/Button";
import { Dialog } from "@/components/ui/Dialog";

/**
 * True once nothing was pressed for half a second, for a primary button that must not get a click meant for the page. The page says
 * when a question comes up, so it can wait for somebody in the middle of clicking: each press starts the wait again.
 */
export function useSoon(): boolean {
  const [soon, setSoon] = useState(false);
  useEffect(() => {
    if (soon) return;
    let wait: number;
    const start = () => {
      window.clearTimeout(wait);
      wait = window.setTimeout(() => setSoon(true), 500);
    };
    start();
    const presses = ["pointerdown", "keydown"] as const;
    for (const press of presses) window.addEventListener(press, start, true);
    return () => {
      window.clearTimeout(wait);
      for (const press of presses)
        window.removeEventListener(press, start, true);
    };
  }, [soon]);
  return soon;
}

/** Whether it can start something, which then has a log that others may read. */
const runs = ({ kind }: Need) =>
  ["agent", "graph", "tool", "everything"].includes(kind);

export function PermissionPrompt({
  title,
  author,
  missing,
  onAnswer,
}: {
  title: string;
  author: string | null;
  missing: Need[];
  onAnswer: (allowed: boolean) => void;
}) {
  const soon = useSoon();
  const everything = missing.some((need) => need.kind === "everything");
  return (
    <Dialog
      open
      onOpenChange={() => onAnswer(false)}
      title="Let this page use primer as you?"
      description={
        <>
          <bdi className="block break-words font-semibold">{title}</bdi>
          {author === null ? null : (
            <span className="block break-words">
              Made by <bdi>{author}</bdi>
            </span>
          )}
        </>
      }
    >
      <p className="mb-1 text-[13px]">It wants to:</p>
      <NeedList needs={missing} />
      {everything ? (
        <Banner tone="warn" className="mt-3">
          This is everything you can do yourself: read, change and delete. What
          it changes stays changed, also in what your agents do later. Allow it
          only if you trust who made the page.
        </Banner>
      ) : null}
      <p className="mt-3 text-[12px] text-text-muted">
        It acts with your access.{" "}
        {everything || missing.every(onlyReads)
          ? null
          : "What it changes stays changed, also in what your agents do later. "}
        {missing.some(runs)
          ? "What it runs can be kept in the workspace the page belongs to, for everybody there to read. "
          : null}
        You can take this back in the bar above the page; what it has started by
        then keeps running.
      </p>
      <div className="mt-4 flex justify-end gap-2">
        <Button variant="ghost" onClick={() => onAnswer(false)}>
          Not now
        </Button>
        <Button
          variant="primary"
          disabled={!soon}
          onClick={() => onAnswer(true)}
        >
          Allow
        </Button>
      </div>
    </Dialog>
  );
}

export function SignInPrompt({
  title,
  onAnswer,
}: {
  title: string;
  onAnswer: (signIn: boolean) => void;
}) {
  const soon = useSoon();
  return (
    <Dialog
      open
      onOpenChange={() => onAnswer(false)}
      title="Sign in to go on?"
      description={
        <>
          <bdi className="block break-words font-semibold">{title}</bdi>
          This page wants to use primer as you, and you are not signed in. You
          come back to it.
        </>
      }
    >
      <div className="mt-4 flex justify-end gap-2">
        <Button variant="ghost" onClick={() => onAnswer(false)}>
          Not now
        </Button>
        <Button
          variant="primary"
          disabled={!soon}
          onClick={() => onAnswer(true)}
        >
          Sign in
        </Button>
      </div>
    </Dialog>
  );
}
