import { useState } from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
} from "@tanstack/react-query";
import { useNavigate, useLocation } from "react-router-dom";
import { FileText, Folder, FolderOpen, Minus, Plus } from "lucide-react";
import { apiDelete, apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import {
  Button,
  ContextMenu,
  ContextMenuItem,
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

// The files tab: a lazy collapsible tree rooted at ".", one directory per
// read. SSE workspace.file_changed invalidates these queries (the event
// stream maps it onto the ["files", wid] prefix); the fallback poll is off
// while the stream is live.
export function FilesPanel({ workspaceId }: { workspaceId: string }) {
  return <FilesPanelInner key={workspaceId} workspaceId={workspaceId} />;
}

function FilesPanelInner({ workspaceId }: { workspaceId: string }) {
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [newFileDir, setNewFileDir] = useState<string | null>(null);
  const [newFileName, setNewFileName] = useState("");
  const [renaming, setRenaming] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);
  const { isAdmin, auth } = useAuth();
  const userId = auth?.principal?.id ?? null;

  const toggleDir = (dirPath: string): void => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(dirPath)) {
        next.delete(dirPath);
      } else {
        next.add(dirPath);
      }
      return next;
    });
  };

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
    mutationFn: ({ dir, name }: { dir: string; name: string }) =>
      apiPut(
        `/workspaces/${encodeURIComponent(workspaceId)}/files?path=${encodeURIComponent(joinPath(dir, name))}`,
        { content: "", encoding: "text" },
      ),
    onSuccess: () => {
      invalidate();
      setNewFileDir(null);
      setNewFileName("");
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

  return (
    <div className="flex flex-col gap-2 p-3">
      <TreeDirectory
        workspaceId={workspaceId}
        dirPath="."
        depth={0}
        expanded={expanded}
        canWrite={canWrite}
        renaming={renaming}
        renameValue={renameValue}
        newFileDir={newFileDir}
        newFileName={newFileName}
        setRenaming={setRenaming}
        setRenameValue={setRenameValue}
        setNewFileDir={setNewFileDir}
        setNewFileName={setNewFileName}
        toggleDir={toggleDir}
        collapseAll={() => setExpanded(new Set())}
        createFile={createFile}
        renameFile={renameFile}
        deleteEntry={deleteEntry}
      />
    </div>
  );
}

interface TreeDirectoryProps {
  workspaceId: string;
  dirPath: string;
  depth: number;
  expanded: Set<string>;
  canWrite: boolean;
  renaming: string | null;
  renameValue: string;
  newFileDir: string | null;
  newFileName: string;
  setRenaming: (value: string | null) => void;
  setRenameValue: (value: string) => void;
  setNewFileDir: (value: string | null) => void;
  setNewFileName: (value: string) => void;
  toggleDir: (path: string) => void;
  collapseAll: () => void;
  createFile: UseMutationResult<
    unknown,
    unknown,
    { dir: string; name: string },
    unknown
  >;
  renameFile: UseMutationResult<
    unknown,
    unknown,
    { src: string; dst: string },
    unknown
  >;
  deleteEntry: UseMutationResult<unknown, unknown, string, unknown>;
}

function TreeDirectory({
  workspaceId,
  dirPath,
  depth,
  expanded,
  canWrite,
  renaming,
  renameValue,
  newFileDir,
  newFileName,
  setRenaming,
  setRenameValue,
  setNewFileDir,
  setNewFileName,
  toggleDir,
  collapseAll,
  createFile,
  renameFile,
  deleteEntry,
}: TreeDirectoryProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const pushToast = useToastStore((s) => s.push);

  const files = useQuery({
    queryKey: queryKeys.filesTree(workspaceId, dirPath),
    queryFn: ({ signal }) =>
      apiGet<FilesPage>(
        `/workspaces/${encodeURIComponent(workspaceId)}/files?path=${encodeURIComponent(dirPath)}`,
        { signal },
      ),
  });

  const activeFilePath = (() => {
    const match = location.pathname.match(/^\/studio\/w\/[^/]+\/files\/(.*)$/);
    return match ? match[1] : null;
  })();

  const entries = files.data?.items ?? [];
  const sortedEntries = [...entries].sort((a, b) => {
    // Directories first, then files; alphabetical by basename, case-insensitive
    if (a.kind !== b.kind) return a.kind === "dir" ? -1 : 1;
    const aName = (a.path.split("/").pop() ?? a.path).toLowerCase();
    const bName = (b.path.split("/").pop() ?? b.path).toLowerCase();
    return aName.localeCompare(bName);
  });

  const rowActions = (entry: FileEntry) => (
    <>
      {entry.kind === "dir" ? (
        <>
          <ContextMenuItem onSelect={() => toggleDir(entry.path)}>
            {expanded.has(entry.path) ? "Collapse" : "Expand"}
          </ContextMenuItem>
          {canWrite ? (
            <ContextMenuItem
              onSelect={() => {
                setNewFileDir(entry.path);
                if (!expanded.has(entry.path)) toggleDir(entry.path);
                setNewFileName("");
              }}
            >
              New file here
            </ContextMenuItem>
          ) : null}
        </>
      ) : (
        <ContextMenuItem
          onSelect={() =>
            navigate(
              `/studio/w/${encodeURIComponent(workspaceId)}/files/${entry.path.replace(/^\/+/, "")}`,
            )
          }
        >
          Open
        </ContextMenuItem>
      )}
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
    <>
      {depth === 0 && (canWrite || expanded.size > 0) ? (
        <div className="flex items-center gap-2">
          {canWrite && newFileDir === null ? (
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                setNewFileDir(".");
                setNewFileName("");
              }}
            >
              New file
            </Button>
          ) : null}
          {expanded.size > 0 ? (
            <Button variant="ghost" size="sm" onClick={collapseAll}>
              Collapse all
            </Button>
          ) : null}
        </div>
      ) : null}

      {newFileDir === dirPath ? (
        <form
          className={
            depth > 0
              ? "ml-[11px] border-l border-border-subtle/70 pl-2 py-1 flex items-end gap-2"
              : "flex items-end gap-2"
          }
          onSubmit={(e) => {
            e.preventDefault();
            if (newFileName.trim()) {
              createFile.mutate({ dir: newFileDir, name: newFileName.trim() });
            }
          }}
        >
          <div className="flex-1">
            <Input
              aria-label={
                newFileDir === "." ? "New file" : `New file in ${newFileDir}`
              }
              value={newFileName}
              onChange={(e) => setNewFileName(e.target.value)}
              placeholder="notes.txt"
              autoFocus
            />
          </div>
          <Button
            type="submit"
            variant="primary"
            size="sm"
            busy={createFile.isPending}
          >
            Create
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => {
              setNewFileDir(null);
              setNewFileName("");
            }}
          >
            Cancel
          </Button>
        </form>
      ) : null}

      {files.isLoading ? (
        <div className="flex flex-col gap-2">
          <Skeleton className="h-7 w-full" />
          <Skeleton className="h-7 w-full" />
          <Skeleton className="h-7 w-3/4" />
        </div>
      ) : sortedEntries.length === 0 ? (
        <p className="px-2 py-1 text-[12px] text-text-muted">Empty folder</p>
      ) : (
        <ul
          role={depth === 0 ? "tree" : "group"}
          aria-label={depth === 0 ? "Workspace files" : undefined}
          className={
            depth > 0
              ? "ml-[11px] border-l border-border-subtle/70 pl-2 flex flex-col gap-0.5"
              : "flex flex-col gap-0.5"
          }
        >
          {sortedEntries.map((entry) => {
            const isActive = activeFilePath === entry.path.replace(/^\/+/, "");
            return (
              <li
                key={entry.path}
                role="treeitem"
                tabIndex={-1}
                aria-expanded={
                  entry.kind === "dir" ? expanded.has(entry.path) : undefined
                }
                aria-selected={entry.kind === "file" ? isActive : undefined}
              >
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
                    {entry.kind === "dir" ? (
                      <button
                        type="button"
                        onClick={() => toggleDir(entry.path)}
                        aria-expanded={expanded.has(entry.path)}
                        className="group flex w-full items-center gap-1.5 rounded-md px-1.5 py-1 text-left hover:bg-bg-hover"
                      >
                        <span
                          aria-hidden="true"
                          data-testid="folder-toggle"
                          className="flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] border border-border-subtle bg-bg-2/70 text-text-muted transition-colors group-hover:border-border-control group-hover:text-text"
                        >
                          {expanded.has(entry.path) ? (
                            <Minus size={10} strokeWidth={2.25} />
                          ) : (
                            <Plus size={10} strokeWidth={2.25} />
                          )}
                        </span>
                        {expanded.has(entry.path) ? (
                          <FolderOpen
                            aria-hidden="true"
                            size={14}
                            className="shrink-0 text-accent"
                          />
                        ) : (
                          <Folder
                            aria-hidden="true"
                            size={14}
                            className="shrink-0 text-text-muted"
                          />
                        )}
                        <span
                          className={`min-w-0 flex-1 truncate text-[13px] ${expanded.has(entry.path) ? "font-medium text-text" : "text-text-secondary"}`}
                        >
                          {entry.path.split("/").pop() ?? entry.path}
                        </span>
                      </button>
                    ) : (
                      <button
                        type="button"
                        onClick={() =>
                          navigate(
                            `/studio/w/${encodeURIComponent(workspaceId)}/files/${entry.path.replace(/^\/+/, "")}`,
                          )
                        }
                        className={`flex w-full items-center gap-2 rounded-md px-1.5 py-1 text-left hover:bg-bg-hover ${isActive ? "bg-accent-dim text-accent font-medium" : ""}`}
                      >
                        <span className="w-4 shrink-0"></span>
                        <FileText
                          aria-hidden="true"
                          size={14}
                          className={`shrink-0 ${isActive ? "text-accent" : "text-text-muted"}`}
                        />
                        <span
                          className={`min-w-0 flex-1 truncate text-[13px] ${isActive ? "text-accent" : "text-text-secondary"}`}
                        >
                          {entry.path.split("/").pop() ?? entry.path}
                        </span>
                        <span className="shrink-0 text-[12px] tabular-nums text-text-muted">
                          {formatSize(entry.size_bytes)}
                        </span>
                      </button>
                    )}
                  </ContextMenu>
                )}
                {entry.kind === "dir" && expanded.has(entry.path) ? (
                  <TreeDirectory
                    workspaceId={workspaceId}
                    dirPath={entry.path}
                    depth={depth + 1}
                    expanded={expanded}
                    canWrite={canWrite}
                    renaming={renaming}
                    renameValue={renameValue}
                    newFileDir={newFileDir}
                    newFileName={newFileName}
                    setRenaming={setRenaming}
                    setRenameValue={setRenameValue}
                    setNewFileDir={setNewFileDir}
                    setNewFileName={setNewFileName}
                    toggleDir={toggleDir}
                    collapseAll={collapseAll}
                    createFile={createFile}
                    renameFile={renameFile}
                    deleteEntry={deleteEntry}
                  />
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </>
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
