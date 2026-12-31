import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronLeft } from "lucide-react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, apiDelete, apiPost, readRefusal } from "@/api/client";
import { NeedList } from "@/artifact/NeedList";
import { Badge, Banner, Button, Skeleton } from "@/components/ui";
import { PublicCard } from "@/features/artifacts/PublicCard";
import { ConfirmDialog } from "../shared";
import { formatRelativeDate } from "@/lib/format-date";
import { formatSize } from "@/lib/format-size";
import { AccessForm } from "./AccessForm";
import { DetailsDialog } from "./DetailsDialog";
import { VersionList } from "./VersionList";
import {
  artifactUrl,
  artifactsKey,
  useArtifact,
  useChange,
  useVersions,
  WHO,
} from "./use-artifacts";

const LINK_BUTTON =
  "inline-flex h-8 items-center rounded-md border border-border-control bg-bg-2 px-3 text-[13px] font-medium text-text hover:bg-bg-hover max-sm:min-h-[44px]";

function plural(count: number, word: string): string {
  return `${count} ${count === 1 ? word : `${word}s`}`;
}

function Back() {
  return (
    <Link
      to="/platform/artifacts"
      className="inline-flex items-center gap-1 self-start text-[13px] text-text-muted hover:text-text"
    >
      <ChevronLeft aria-hidden="true" size={14} />
      All artifacts
    </Link>
  );
}

/** One artifact: where it opens, what is published, and who may open it. */
export function ArtifactPanel({ id }: { id: string }) {
  const query = useArtifact(id);
  const page = query.data;
  const mayChange = page != null && page.may !== "read";
  const versions = useVersions(id, mayChange);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [details, setDetails] = useState(false);
  const [offline, setOffline] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const { busy, run } = useChange();

  if (query.isPending) {
    return <Skeleton className="h-24 w-full" data-testid="artifact-loading" />;
  }
  // What is on screen stays when reading it again fails: a dialog may be open over it. Not when it is no longer theirs to see.
  const refused =
    query.error instanceof ApiError &&
    (query.error.status === 403 || query.error.status === 404);
  if (page == null || refused) {
    return (
      <div className="flex min-w-0 max-w-[80ch] flex-col gap-4">
        <Back />
        <Banner
          tone="danger"
          title="Couldn't open this artifact"
          onRetry={() => void query.refetch()}
        >
          {readRefusal(query.error).message}
        </Banner>
      </div>
    );
  }

  const draft = page.draft;
  // The draft stays after it was published: it is new when nothing was
  // published since it was taken.
  const publishedAt = versions.data?.[0]?.published_at;
  const draftIsNew =
    draft != null &&
    (!page.versions?.length ||
      (publishedAt != null &&
        Date.parse(draft.taken_at) > Date.parse(publishedAt)) ||
      // Nobody can tell: better to offer it than to hide it.
      (publishedAt == null && versions.isError));

  const takeOffline = async (): Promise<void> => {
    if (
      await run(() => apiPost(`${artifactUrl(id)}/unpublish`), "Taken offline")
    ) {
      setOffline(false);
    }
  };
  const remove = async (): Promise<void> => {
    await run(async () => {
      await apiDelete(artifactUrl(id));
      // Before everything is read again: this page would find nothing.
      navigate("/platform/artifacts", { replace: true });
    }, "Deleted");
  };

  return (
    <div className="flex min-w-0 max-w-[80ch] flex-col gap-4">
      <Back />

      {query.error != null ? (
        <Banner
          tone="warn"
          title="Couldn't read this artifact again"
          onRetry={() => void query.refetch()}
        >
          {readRefusal(query.error).message}
        </Banner>
      ) : null}

      {page.asks_public != null && page.may === "owner" ? (
        <PublicCard
          key={`${page.id} ${page.asks_public.at}`}
          page={page}
          onAnswered={() =>
            void queryClient.invalidateQueries({ queryKey: artifactsKey })
          }
        />
      ) : null}

      <header className="flex min-w-0 flex-col gap-2">
        <div className="flex min-w-0 flex-col">
          <h1 className="min-w-0 break-words text-[18px] font-semibold text-text">
            {page.title}
          </h1>
          {page.description ? (
            <p className="min-w-0 break-words text-[13px] text-text-secondary">
              {page.description}
            </p>
          ) : null}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {page.live != null ? (
            <Badge tone="success">Published</Badge>
          ) : (
            <Badge tone="neutral">Not published</Badge>
          )}
          <Badge tone="neutral">{WHO[page.visibility].label}</Badge>
        </div>
        <p className="break-all text-[13px] text-text-muted">
          {`${window.location.origin}/a/${page.slug}`}
        </p>
      </header>

      <div className="flex flex-wrap gap-2">
        {page.url != null ? (
          <a
            href={page.url}
            target="_blank"
            rel="noopener noreferrer"
            className={LINK_BUTTON}
          >
            Open
          </a>
        ) : null}
        {page.preview_url != null ? (
          <a
            href={page.preview_url}
            target="_blank"
            rel="noopener noreferrer"
            className={LINK_BUTTON}
          >
            Preview the draft
          </a>
        ) : null}
        {draftIsNew ? (
          <Button
            variant="primary"
            size="sm"
            busy={busy}
            onClick={() =>
              void run(() => apiPost(`${artifactUrl(id)}/publish`), "Published")
            }
          >
            Publish the draft
          </Button>
        ) : null}
        {mayChange ? (
          <Button size="sm" onClick={() => setDetails(true)}>
            Edit details
          </Button>
        ) : null}
        {mayChange && page.live != null ? (
          <Button size="sm" onClick={() => setOffline(true)}>
            Take offline
          </Button>
        ) : null}
        {page.may === "owner" ? (
          <Button variant="danger" size="sm" onClick={() => setDeleting(true)}>
            Delete
          </Button>
        ) : null}
      </div>

      {mayChange ? (
        <>
          <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
            <h2 className="text-[15px] font-semibold text-text">Draft</h2>
            {draft ? (
              <div className="mt-3 flex min-w-0 flex-col gap-2">
                <p className="text-[13px] text-text-secondary">
                  {plural(draft.files, "file")}, {formatSize(draft.size)}, taken{" "}
                  <time dateTime={draft.taken_at}>
                    {formatRelativeDate(draft.taken_at)}
                  </time>
                  .
                </p>
                {draft.needs.length > 0 ? (
                  <div className="flex min-w-0 flex-col gap-2">
                    <p className="text-[13px] text-text-secondary">
                      It asks its viewer for:
                    </p>
                    <NeedList needs={draft.needs} />
                  </div>
                ) : null}
              </div>
            ) : (
              <p className="mt-3 text-[13px] text-text-muted">
                There is no draft.
              </p>
            )}
          </section>

          <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
            <h2 className="text-[15px] font-semibold text-text">Versions</h2>
            <div className="mt-3">
              <VersionList page={page} />
            </div>
          </section>
        </>
      ) : null}

      {page.may === "owner" ? (
        <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
          <h2 className="text-[15px] font-semibold text-text">Access</h2>
          <div className="mt-3">
            <AccessForm page={page} />
          </div>
        </section>
      ) : null}

      {details ? (
        <DetailsDialog page={page} onClose={() => setDetails(false)} />
      ) : null}
      <ConfirmDialog
        open={offline}
        onOpenChange={setOffline}
        title="Take this artifact offline?"
        description="Nobody can open it until a version is shown again. Its draft and versions stay."
        confirmLabel="Take it offline"
        busy={busy}
        onConfirm={() => void takeOffline()}
      />
      <ConfirmDialog
        open={deleting}
        onOpenChange={setDeleting}
        title="Delete this artifact?"
        description="Its draft and all of its versions are deleted, and its address stops working. This cannot be undone."
        confirmLabel="Delete"
        busy={busy}
        onConfirm={() => void remove()}
      />
    </div>
  );
}
