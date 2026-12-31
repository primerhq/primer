import { NeedList } from "@/artifact/NeedList";
import { apiPost, readRefusal } from "@/api/client";
import type { ArtifactInfo } from "@/api/types";
import { Banner, Badge, Button, Skeleton } from "@/components/ui";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";
import { formatSize } from "@/lib/format-size";
import {
  artifactUrl,
  useChange,
  useUserNames,
  useVersions,
} from "./use-artifacts";

/** The versions that are kept, newest first, and the way back to one of them. */
export function VersionList({ page }: { page: ArtifactInfo }) {
  const versions = useVersions(page.id, true);
  const { busy, run } = useChange();
  const names = useUserNames(
    (versions.data ?? [])
      .map((version) => version.published_by)
      .filter((id): id is string => id != null),
  );

  if (versions.isPending) {
    return (
      <div data-testid="versions-loading">
        <Skeleton className="h-14 w-full" />
      </div>
    );
  }
  if (versions.data == null) {
    return (
      <Banner
        tone="danger"
        title="Couldn't load the versions"
        onRetry={() => void versions.refetch()}
      >
        {readRefusal(versions.error).message}
      </Banner>
    );
  }
  const list = versions.data;
  if (list.length === 0) {
    return (
      <p className="text-[13px] text-text-muted">Nothing was published yet.</p>
    );
  }

  return (
    <ul
      aria-label="Versions"
      className="divide-y divide-border-subtle rounded-lg border border-border-subtle"
    >
      {list.map((version) => (
        <li
          key={version.number}
          className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3"
        >
          <span className="text-[13px] text-text">
            Version {version.number}
          </span>
          {version.live ? (
            <Badge tone="success">People see this one</Badge>
          ) : null}
          <span className="text-[13px] text-text-muted">
            {version.published_by != null && names != null
              ? `${names[version.published_by] ?? "A deleted account"}, `
              : ""}
            <time
              dateTime={version.published_at}
              title={formatFullDate(version.published_at)}
            >
              {formatRelativeDate(version.published_at)}
            </time>
            {`, ${version.files} ${version.files === 1 ? "file" : "files"}, ${formatSize(version.size)}`}
          </span>
          {!version.live ? (
            <Button
              variant="secondary"
              size="sm"
              className="ml-auto"
              aria-label={`Show version ${version.number}`}
              blocked={busy}
              onClick={() =>
                void run(
                  () =>
                    apiPost(`${artifactUrl(page.id)}/activate`, {
                      number: version.number,
                    }),
                  `People see version ${version.number} now`,
                )
              }
            >
              Show this one
            </Button>
          ) : null}
          {version.needs.length > 0 ? (
            <details className="basis-full">
              <summary className="text-[13px] text-text-secondary">
                What it asks its viewer for
              </summary>
              <NeedList needs={version.needs} />
            </details>
          ) : null}
        </li>
      ))}
    </ul>
  );
}
