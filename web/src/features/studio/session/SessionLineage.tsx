import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { WorkspaceSession } from "@/api/types";
import { ChildSessionsPanel } from "./ChildSessionsPanel";

// Under the session's name, when there is something to say: who started it,
// and what it started. Takes no room otherwise.
export function SessionLineage({
  wid,
  sid,
  parentId,
  canWrite,
}: {
  wid: string;
  sid: string;
  parentId: string;
  canWrite: boolean;
}) {
  // Nothing is said about a parent that cannot be read.
  const parent = useQuery({
    queryKey: queryKeys.session(parentId),
    queryFn: ({ signal }) =>
      apiGet<WorkspaceSession>(`/sessions/${encodeURIComponent(parentId)}`, {
        signal,
      }),
    enabled: parentId !== "",
  });
  return (
    <div className="flex shrink-0 flex-wrap items-center gap-x-3 border-b border-border-subtle px-2 py-1 empty:hidden sm:px-4">
      {parent.data ? (
        <p className="min-w-0 truncate text-[13px] text-text-muted">
          Started by{" "}
          <Link
            to={`/studio/w/${encodeURIComponent(parent.data.workspace_id)}/s/${encodeURIComponent(parentId)}`}
            className="text-text-secondary underline underline-offset-2 hover:text-text"
          >
            {parent.data.name ?? parentId}
          </Link>
        </p>
      ) : null}
      <ChildSessionsPanel wid={wid} sid={sid} canWrite={canWrite} />
    </div>
  );
}
