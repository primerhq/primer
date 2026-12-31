import {
  Link,
  Route,
  Routes,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { Badge, Banner, EmptyState, Select, Skeleton } from "@/components/ui";
import { readRefusal } from "@/api/client";
import { useWorkspaces } from "@/features/studio/use-workspaces";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";
import { ShowMore } from "../shared";
import { ArtifactPanel } from "./ArtifactPanel";
import { artifactHref, useArtifacts, WHO } from "./use-artifacts";

// /platform/artifacts is the list and /platform/artifacts/<id> one of them.
// The chosen workspace is the search parameter "workspace", so the browser's
// back button works; none means all.
export function ArtifactsPage() {
  return (
    <Routes>
      <Route index element={<ArtifactList />} />
      <Route path=":id" element={<One />} />
    </Routes>
  );
}

function One() {
  const { id } = useParams();
  if (id == null) return null;
  return <ArtifactPanel key={id} id={id} />;
}

function ArtifactList() {
  const [params, setParams] = useSearchParams();
  const workspace = params.get("workspace");
  const list = useArtifacts(workspace);
  const workspaces = useWorkspaces();
  const rows = workspaces.data?.items ?? [];
  const known = rows.flatMap(({ id, name }) =>
    id ? [{ value: id, label: name || id }] : [],
  );
  const options = [
    { value: "all", label: "All workspaces" },
    ...known,
    ...(workspace != null && !known.some(({ value }) => value === workspace)
      ? [{ value: workspace, label: workspace }]
      : []),
  ];
  const choose = (value: string) =>
    setParams(value === "all" ? {} : { workspace: value });
  const empty = list.items.length === 0;

  return (
    <div className="flex min-w-0 flex-col gap-4">
      <header className="flex flex-wrap items-center gap-3">
        <h1 className="text-[18px] font-semibold text-text">Artifacts</h1>
        <Select
          aria-label="Workspace"
          className="min-w-0 max-w-[240px]"
          value={workspace ?? "all"}
          options={options}
          onValueChange={choose}
        />
      </header>
      {list.error != null ? (
        <Banner
          tone="danger"
          title="Couldn't load the artifacts"
          onRetry={() => void list.refetch()}
        >
          {readRefusal(list.error).message}
        </Banner>
      ) : null}
      {list.isPending ? (
        <div className="flex flex-col gap-2" data-testid="artifacts-loading">
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
        </div>
      ) : null}
      {list.isSuccess && empty && !list.hasNextPage ? (
        <EmptyState
          heading={
            workspace == null
              ? "No artifacts yet"
              : "No artifacts from this workspace"
          }
          guidance="An artifact is a web page an agent makes for you, such as a report or a small tool. Ask for one in a session."
        />
      ) : null}
      {!empty ? (
        <div className="overflow-hidden rounded-xl border border-border-subtle bg-bg-1/75 shadow-[inset_0_1px_0_oklch(1_0_0/0.06),var(--shadow-sm)]">
          <ul aria-label="Artifacts" className="divide-y divide-border-subtle">
            {list.items.map((artifact) => {
              return (
                <li
                  key={artifact.id}
                  className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3"
                >
                  <div className="min-w-0 flex-1 basis-60">
                    <Link
                      to={artifactHref(artifact.id)}
                      className="block break-words text-[14px] text-text hover:text-accent"
                    >
                      {artifact.title}
                    </Link>
                    <span className="block break-all text-[12px] text-text-muted">
                      /a/{artifact.slug}
                    </span>
                  </div>
                  {artifact.asks_public != null && artifact.may === "owner" ? (
                    <Badge tone="warn">Waits for your yes</Badge>
                  ) : null}
                  {artifact.live == null ? (
                    <Badge tone="neutral">Not published</Badge>
                  ) : null}
                  <Badge tone={artifact.live == null ? "neutral" : "success"}>
                    {WHO[artifact.visibility].label}
                  </Badge>
                  <time
                    dateTime={artifact.updated_at}
                    title={formatFullDate(artifact.updated_at)}
                    className="text-[12px] text-text-muted"
                  >
                    {formatRelativeDate(artifact.updated_at)}
                  </time>
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}
      {list.hasNextPage ? (
        <ShowMore
          busy={list.isFetching}
          byItself={list.error == null}
          onShow={list.fetchNextPage}
        />
      ) : null}
    </div>
  );
}
