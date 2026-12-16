import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { FileText, Folder, FolderOpen } from "lucide-react";
import { apiDelete, apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import {
  Button,
  ContextMenu,
  ContextMenuItem,
  EmptyState,
  FormField,
  Input,
  Skeleton,
  useToastStore,
} from "@/components/ui";
import { useAuth } from "@/features/auth/useAuth";
import type { Access, FileEntry } from "@/api/types";

interface FilesPage {
  items: FileEntry[];
  offset?: number;
  length?: number;
  total?: number;
  path?: string;
}

// The files tab: a lazy directory tree, one directory per read. SSE
// workspace.file_changed invalidates these queries (the event stream maps
// it onto the ["files", wid] prefix); the fallback poll is off while the
// stream is live.
export function FilesPanel({ workspaceId }: { workspaceId: string }) {
  const [path, setPath] = useState(".");
  const [newFileName, setNewFileName] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);
  const navigate = useNavigate();
  const { isAdmin, auth } = useAuth();
  const userId = auth?.principal?.id ?? null;

  const files = useQuery({
    queryKey: queryKeys.filesTree(workspaceId, path),
    queryFn: ({ signal }) =>
      apiGet<FilesPage>(
        `/workspaces/${encodeURIComponent(workspaceId)}/files?path=${encodeURIComponent(path)}`,
        { signal },
      ),
  });

  // Write access, cached 60s: the row's owners plus "full" grants write;
  // admins always write. Read-only workspaces disable every write action.
  const access = useQuery({
    queryKey: queryKeys.workspaceAccess(workspaceId),
    queryFn: ({ signal }) =>
      apiGet<Access>(`/workspaces/${encodeURIComponent(workspaceId)}/access`, {
        signal,
      }),
    staleTime: 60_000,
  });
  const canWrite =
    isAdmin ||
    Boolean(
      userId &&
        (access.data?.owners?.includes(userId) ||
          access.data?.grants?.[userId] === "full"),
    );

  const invalidate = (): void => {
    void queryClient.invalidateQueries({ queryKey: ["files", workspaceId] });
  };

  const createFile = useMutation({
    mutationFn: (name: string) =>
      apiPut(
        `/workspaces/${encodeURIComponent(workspaceId)}/files?path=${encodeURIComponent(joinPath(path, name))}`,
        { content: "", encoding: "utf-8" },
      ),
    onSuccess: () => {
      invalidate();
      setNewFileName(null);
      pushToast({ tone: "success", message: "File created" });
    },
    onError: (err: unknown) =>
      pushToast({ tone: "error", message: readRefusal(err).message }),
  });

  const renameFile = useMutation({
    mutationFn: ({ src, dst }: { src: string; dst: string }) =>
      apiPost(
        `/workspaces/${encodeURIComponent(workspaceId)}/files/move?src=${encodeURIComponent(src)}&dst=${encodeURIComponent(dst)}`,
      ),
    onSuccess: () => {
      invalidate();
      pushToast({ tone: "success", message: "Renamed" });
    },
    onError: (err: unknown) =>
      pushToast({ tone: "error", message: readRefusal(err).message }),
  });

  const deleteEntry = useMutation({
    mutationFn: (entryPath: string) =>
      apiDelete(
        `/workspaces/${encodeURIComponent(workspaceId)}/files?path=${encodeURIComponent(entryPath)}`,
      ),
    onSuccess: () => {
      invalidate();
      pushToast({ tone: "success", message: "Deleted" });
    },
    onError: (err: unknown) =>
      pushToast({ tone: "error", message: readRefusal(err).message }),
  });

  const [renaming, setRenaming] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState("");

  const entries = files.data?.items ?? [];

  const rowActions = (entry: FileEntry) => (
    <>
      <ContextMenuItem
        onSelect={() =>
          entry.kind === "dir"
            ? setPath(entry.path)
            : navigate(
                `/studio/w/${encodeURIComponent(workspaceId)}/files/${entry.path.replace(/^\/+/, "")}`,
              )
        }
      >
        Open
      </ContextMenuItem>
      {canWrite ? (
        <ContextMenuItem
          onSelect={() => {
            setRenaming(entry.path);
            setRenameValue(entry.path.split("/").pop() ?? "");
          }}
        >
          Rename
        </ContextMenuItem>
      ) : null}
      {canWrite ? (
        <ContextMenuItem onSelect={() => deleteEntry.mutate(entry.path)}>
          Delete
        </ContextMenuItem>
      ) : null}
      <ContextMenuItem
        onSelect={() => {
          void navigator.clipboard
            .writeText(entry.path)
            .then(() => pushToast({ tone: "success", message: "Path copied" }))
            .catch(() =>
              pushToast({ tone: "error", message: "Could not copy path" }),
            );
        }}
      >
        Copy path
      </ContextMenuItem>
    </>
  );

  return (
    <div className="flex flex-col gap-2 p-3">
      {path !== "." ? (
        <Button
          variant="ghost"
          size="sm"
          onClick={() => setPath(parentPath(path))}
        >
          Up one level
        </Button>
      ) : null}

      {canWrite ? (
        newFileName == null ? (
          <Button
            variant="secondary"
            size="sm"
            onClick={() => setNewFileName("")}
          >
            New file
          </Button>
        ) : (
          <form
            className="flex items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              if (newFileName.trim()) createFile.mutate(newFileName.trim());
            }}
          >
            <div className="flex-1">
              <FormField label="File name" required>
                <Input
                  value={newFileName}
                  onChange={(e) => setNewFileName(e.target.value)}
                  placeholder="notes.txt"
                  autoFocus
                />
              </FormField>
            </div>
            <Button
              type="submit"
              variant="primary"
              size="sm"
              busy={createFile.isPending}
            >
              Create
            </Button>
          </form>
        )
      ) : null}

      {files.isLoading ? (
        <div className="flex flex-col gap-2">
          <Skeleton className="h-7 w-full" />
          <Skeleton className="h-7 w-full" />
          <Skeleton className="h-7 w-3/4" />
        </div>
      ) : entries.length === 0 ? (
        <EmptyState
          icon={FolderOpen}
          heading="This folder is empty"
          guidance={
            canWrite
              ? "Create a file to get started."
              : "Nothing here yet. You have read-only access to this workspace."
          }
          action={
            canWrite ? (
              <Button
                variant="secondary"
                size="sm"
                onClick={() => setNewFileName("")}
              >
                New file
              </Button>
            ) : undefined
          }
        />
      ) : (
        <ul className="flex flex-col gap-0.5">
          {entries.map((entry) => (
            <li key={entry.path}>
              {renaming === entry.path ? (
                <form
                  className="flex items-center gap-2 px-2 py-1"
                  onSubmit={(e) => {
                    e.preventDefault();
                    const dir = parentPath(entry.path);
                    const dst = joinPath(dir, renameValue.trim());
                    if (dst && dst !== entry.path) {
                      renameFile.mutate({ src: entry.path, dst });
                    }
                    setRenaming(null);
                  }}
                >
                  <Input
                    value={renameValue}
                    onChange={(e) => setRenameValue(e.target.value)}
                    autoFocus
                    aria-label="New name"
                  />
                  <Button type="submit" size="sm" variant="primary">
                    Save
                  </Button>
                </form>
              ) : (
                <ContextMenu menu={rowActions(entry)}>
                  <button
                    type="button"
                    onClick={() =>
                      entry.kind === "dir"
                        ? setPath(entry.path)
                        : navigate(
                            `/studio/w/${encodeURIComponent(workspaceId)}/files/${entry.path.replace(/^\/+/, "")}`,
                          )
                    }
                    className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-bg-hover"
                  >
                    {entry.kind === "dir" ? (
                      <Folder
                        aria-hidden="true"
                        size={14}
                        className="shrink-0 text-text-muted"
                      />
                    ) : (
                      <FileText
                        aria-hidden="true"
                        size={14}
                        className="shrink-0 text-text-muted"
                      />
                    )}
                    <span className="min-w-0 flex-1 truncate text-[13px] text-text-secondary">
                      {entry.path.split("/").pop() ?? entry.path}
                    </span>
                    {entry.kind === "file" ? (
                      <span className="shrink-0 text-[12px] tabular-nums text-text-muted">
                        {formatSize(entry.size_bytes)}
                      </span>
                    ) : null}
                  </button>
                </ContextMenu>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function joinPath(dir: string, name: string): string {
  return dir === "." ? name : `${dir.replace(/\/+$/, "")}/${name}`;
}

function parentPath(path: string): string {
  const trimmed = path.replace(/\/+$/, "");
  const idx = trimmed.lastIndexOf("/");
  return idx <= 0 ? "." : trimmed.slice(0, idx);
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
