// The owner's yes or no to a page that asks to open without a sign-in, shown
// in the session it was asked in, also after that has ended, and on the
// artifact's own page.
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useSoon } from "@/artifact/PermissionPrompt";
import { Button, useToastStore } from "@/components/ui";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { ArtifactInfo, ArtifactListing } from "@/api/types";

export function PublicCard({
  page,
  onAnswered,
}: {
  page: ArtifactInfo;
  onAnswered: () => void;
}) {
  const pushToast = useToastStore((s) => s.push);
  const [sending, setSending] = useState(false);
  // It comes up by itself: a click meant for what was there is no yes.
  const soon = useSoon();
  const look = page.url ?? page.preview_url;

  const answer = async (decision: "confirm" | "refuse"): Promise<void> => {
    setSending(true);
    try {
      await apiPost(`/artifacts/${encodeURIComponent(page.id)}/public`, {
        decision,
      });
      if (decision === "confirm")
        pushToast({ tone: "success", message: "The page is public now" });
      onAnswered();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        pushToast({ tone: "info", message: "Already answered" });
        onAnswered();
        return;
      }
      pushToast({ tone: "error", message: "Could not save your answer" });
      setSending(false);
    }
  };

  return (
    <section
      aria-label="Make this page public?"
      data-testid="public-card"
      className="rounded-md border border-border-subtle bg-bg-1 px-3 py-3 text-[13px] text-text-secondary"
    >
      <p className="font-medium text-text">Make this page public?</p>
      {/* On its own line: a title cannot go on in our words. */}
      <bdi className="block break-words text-text">{page.title}</bdi>
      <p className="mt-1">
        Anybody on the internet can then open it without signing in, at{" "}
        <span className="break-all">
          {window.location.origin}/a/{page.slug}
        </span>
        . New versions are public at once, also those of other people who may
        change it.
      </p>
      {page.live == null ? (
        <p className="mt-1">
          Nothing is published yet. It opens once a version is.
        </p>
      ) : null}
      {look != null ? (
        <a
          href={look}
          target="_blank"
          rel="noopener noreferrer"
          className="mt-1 inline-block text-accent hover:underline"
        >
          Look at the page first
        </a>
      ) : null}
      <div className="mt-2 flex flex-wrap gap-2">
        <Button
          variant="primary"
          size="sm"
          blocked={sending || !soon}
          onClick={() => void answer("confirm")}
        >
          Make it public
        </Button>
        <Button
          size="sm"
          blocked={sending}
          onClick={() => void answer("refuse")}
        >
          Keep it as it is
        </Button>
      </div>
    </section>
  );
}

export function PublicCards({ sid }: { sid: string }) {
  const queryClient = useQueryClient();
  const asked = useQuery({
    queryKey: queryKeys.artifactsAsking(sid),
    queryFn: ({ signal }) =>
      apiGet<ArtifactListing>(
        `/artifacts?asked_in=${encodeURIComponent(sid)}`,
        { signal },
      ),
    enabled: sid !== "",
    refetchInterval: 15_000,
  });
  const pages = (asked.data?.items ?? []).filter(
    (page) => page.may === "owner" && page.asks_public != null,
  );
  if (pages.length === 0) return null;

  return (
    <div className="flex max-h-[50%] shrink-0 flex-col gap-2 overflow-y-auto border-t border-border-subtle px-4 py-2">
      {pages.map((page) => (
        <PublicCard
          key={`${page.id} ${page.asks_public?.at}`}
          page={page}
          onAnswered={() =>
            void queryClient.invalidateQueries({
              queryKey: queryKeys.artifactsAsking(sid),
            })
          }
        />
      ))}
    </div>
  );
}
