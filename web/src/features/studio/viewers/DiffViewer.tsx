// The diff viewer: one commit's unified diff, plus the workspace's commit
// history so a reader can walk from one commit to the next. Changed files
// render as summary pills (+N green / -N red, tabular-nums); hunks render
// with the @@ header in a muted info tint, added lines on bg-success-dim and
// removed lines on bg-danger-dim, and monospace tabular-nums line numbers.
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { GitCommitHorizontal } from "lucide-react";
import { apiGet, readRefusal } from "@/api/client";
import { Banner, EmptyState, Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { relativeTime } from "@/lib/time";

interface CommitFile {
  path: string;
  status?: string;
  patch?: string;
}

interface CommitShow {
  sha: string;
  subject?: string;
  body?: string | null;
  parent?: string | null;
  files?: CommitFile[];
  files_hidden?: boolean;
}

interface LogCommit {
  sha: string;
  subject: string;
  committed_at?: string;
}

export interface DiffViewerProps {
  wid: string;
  sha: string;
}

export function DiffViewer({ wid, sha }: DiffViewerProps) {
  const navigate = useNavigate();

  const commitQuery = useQuery({
    queryKey: ["commit", wid, sha],
    queryFn: ({ signal }) =>
      apiGet<CommitShow>(
        `/workspaces/${encodeURIComponent(wid)}/commit/${encodeURIComponent(sha)}`,
        { signal },
      ),
    enabled: sha !== "",
  });

  const logQuery = useQuery({
    queryKey: ["commit-log", wid],
    queryFn: ({ signal }) =>
      apiGet<{ commits: LogCommit[] }>(
        `/workspaces/${encodeURIComponent(wid)}/log?limit=50`,
        { signal },
      ),
  });

  if (commitQuery.isPending) {
    return (
      <div className="flex flex-col gap-3 p-6" data-testid="diff-loading">
        <Skeleton className="h-8 w-1/3" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-40 w-full" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }
  if (commitQuery.error != null) {
    return (
      <div className="p-4">
        <Banner
          tone="danger"
          title="Could not read the commit"
          onRetry={() => void commitQuery.refetch()}
        >
          {readRefusal(commitQuery.error).message}
        </Banner>
      </div>
    );
  }

  const commit = commitQuery.data;
  const files = commit?.files ?? [];
  const hidden = commit?.files_hidden === true;

  return (
    <div className="flex h-full min-h-0" data-testid="diff-viewer">
      <div className="min-w-0 flex-1 overflow-auto p-4">
        <div className="mb-3">
          <p className="font-mono text-[13px] text-text">
            {commit?.sha ?? sha}
          </p>
          <p className="mt-1 text-[15px] font-medium text-text">
            {commit?.subject ?? ""}
          </p>
          {commit?.body ? (
            <p className="mt-1 text-[13px] whitespace-pre-wrap text-text-secondary">
              {commit.body}
            </p>
          ) : null}
        </div>

        {hidden ? (
          <p className="mb-3 text-[13px] text-text-muted">
            The state repo diffs are admin-only; this is the commit header.
          </p>
        ) : files.length === 0 ? (
          <EmptyState
            icon={GitCommitHorizontal}
            heading="Empty commit"
            guidance="This commit touched no files."
          />
        ) : (
          <div className="flex flex-col gap-4">
            {files.map((file) => (
              <FileDiff key={file.path} file={file} />
            ))}
          </div>
        )}
      </div>

      <nav
        aria-label="Workspace history"
        className="hidden w-[260px] shrink-0 overflow-auto border-l border-border-subtle p-3 lg:block"
        data-testid="diff-history"
      >
        <p className="mb-2 text-[12px] font-medium tracking-wide text-text-muted uppercase">
          History
        </p>
        <ul className="flex flex-col gap-0.5">
          {(logQuery.data?.commits ?? []).map((c) => (
            <li key={c.sha}>
              <button
                type="button"
                onClick={() =>
                  navigate(
                    `/studio/w/${encodeURIComponent(wid)}/diff/${encodeURIComponent(c.sha)}`,
                  )
                }
                className={cn(
                  "w-full rounded-md px-2 py-1.5 text-left hover:bg-bg-hover",
                  c.sha === sha || c.sha.startsWith(sha)
                    ? "bg-accent-dim"
                    : undefined,
                )}
              >
                <span className="block truncate text-[13px] text-text">
                  {c.subject}
                </span>
                <span className="block font-mono text-[12px] text-text-muted">
                  {c.sha.slice(0, 7)}
                  {c.committed_at != null
                    ? ` - ${relativeTime(c.committed_at)}`
                    : ""}
                </span>
              </button>
            </li>
          ))}
        </ul>
      </nav>
    </div>
  );
}

// ---- one file's patch ---------------------------------------------------------

interface DiffLine {
  kind: "hunk" | "add" | "del" | "ctx";
  text: string;
  oldNo: number | null;
  newNo: number | null;
}

const HUNK_RE = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;

function parsePatch(patch: string): DiffLine[] {
  const out: DiffLine[] = [];
  let oldNo = 0;
  let newNo = 0;
  for (const line of patch.split("\n")) {
    const hunk = HUNK_RE.exec(line);
    if (hunk != null) {
      oldNo = Number(hunk[1] ?? 0);
      newNo = Number(hunk[2] ?? 0);
      out.push({ kind: "hunk", text: line, oldNo: null, newNo: null });
      continue;
    }
    if (line.startsWith("+++") || line.startsWith("---")) continue;
    if (line.startsWith("+")) {
      out.push({ kind: "add", text: line.slice(1), oldNo: null, newNo });
      newNo += 1;
      continue;
    }
    if (line.startsWith("-")) {
      out.push({ kind: "del", text: line.slice(1), oldNo, newNo: null });
      oldNo += 1;
      continue;
    }
    // Context (or the empty line a trailing newline produces).
    out.push({
      kind: "ctx",
      text: line.startsWith(" ") ? line.slice(1) : line,
      oldNo,
      newNo,
    });
    oldNo += 1;
    newNo += 1;
  }
  return out;
}

function countPatch(patch: string): { additions: number; deletions: number } {
  let additions = 0;
  let deletions = 0;
  for (const line of patch.split("\n")) {
    if (line.startsWith("+") && !line.startsWith("+++")) additions += 1;
    else if (line.startsWith("-") && !line.startsWith("---")) deletions += 1;
  }
  return { additions, deletions };
}

function FileDiff({ file }: { file: CommitFile }): React.ReactNode {
  const patch = file.patch ?? "";
  const { additions, deletions } = countPatch(patch);
  const lines = parsePatch(patch);
  return (
    <section
      className="overflow-hidden rounded-md border border-border-subtle"
      data-testid="diff-file"
    >
      <header className="flex items-center gap-2 border-b border-border-subtle bg-bg-1 px-3 py-2">
        <span className="truncate font-mono text-[13px] text-text">
          {file.path}
        </span>
        {file.status != null ? (
          <span className="text-[12px] text-text-muted">{file.status}</span>
        ) : null}
        <span className="ml-auto flex items-center gap-2 text-[12px] tabular-nums">
          <span className="rounded-full bg-success-dim px-2 py-0.5 text-success">
            +{additions}
          </span>
          <span className="rounded-full bg-danger-dim px-2 py-0.5 text-danger">
            -{deletions}
          </span>
        </span>
      </header>
      {lines.length === 0 ? (
        <p className="px-3 py-2 text-[13px] text-text-muted">
          No patch available for this file.
        </p>
      ) : (
        <div className="overflow-x-auto font-mono text-xs leading-relaxed">
          {lines.map((line, i) => (
            <div
              // biome-ignore lint/suspicious/noArrayIndexKey: one commit's patch lines are static, never reordered
              key={i}
              className={cn(
                "flex",
                line.kind === "hunk" && "bg-info-dim/40 text-info",
                line.kind === "add" && "bg-success-dim",
                line.kind === "del" && "bg-danger-dim",
              )}
            >
              <span className="w-10 shrink-0 pr-2 text-right tabular-nums text-text-muted select-none">
                {line.oldNo ?? ""}
              </span>
              <span className="w-10 shrink-0 pr-2 text-right tabular-nums text-text-muted select-none">
                {line.newNo ?? ""}
              </span>
              <span className="min-w-0 flex-1 pr-3 whitespace-pre-wrap">
                {line.text}
              </span>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
