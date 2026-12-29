import { Fragment, type ReactNode, useEffect, useRef, useState } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { readRefusal } from "@/api/client";
import { Banner, Button, EmptyState, Select, Skeleton } from "@/components/ui";
import { useCanWrite } from "@/features/studio/use-can-write";
import { useWorkspaces } from "@/features/studio/use-workspaces";
import { formatSize } from "@/lib/format-size";
import { notifySuccess } from "@/lib/notify";
import { usePreferences } from "@/stores/preferences";
import { ConfirmDialog } from "../shared";
import { FileTable } from "./FileTable";
import { MoveDialog } from "./MoveDialog";
import { UploadButton } from "./UploadButton";
import { UploadList } from "./UploadList";
import { startUploads } from "./uploads";
import {
  baseName,
  deleteStored,
  filesHref,
  readFilesHref,
  storedFilesKey,
  type StoredItem,
  useStoredFiles,
  useStoredFilesUsage,
} from "./use-stored-files";

// /platform/files/<workspace>/<folder>: the address is the place, so a folder
// can be linked to and the browser's back button works.
export function FilesPage() {
  const { workspaceId, folder } = readFilesHref(useLocation().pathname);
  const active = usePreferences((s) => s.activeWorkspaceId);
  const workspaces = useWorkspaces();
  const rows = workspaces.data?.items ?? [];

  if (workspaceId) {
    return (
      <WorkspaceFiles
        key={workspaceId}
        workspaceId={workspaceId}
        folder={folder}
      />
    );
  }
  if (workspaces.error != null) {
    return (
      <Banner
        tone="danger"
        title="Couldn't load the workspaces"
        onRetry={() => void workspaces.refetch()}
      >
        {readRefusal(workspaces.error).message}
      </Banner>
    );
  }
  if (workspaces.isPending) return <Skeleton className="h-14 w-full" />;
  const first = rows.find((row) => row.id === active) ?? rows[0];
  if (first?.id == null) {
    return (
      <EmptyState
        heading="No workspaces yet"
        guidance="Stored files are kept with a workspace. Create one in Studio first."
      />
    );
  }
  return <Navigate to={filesHref(first.id)} replace />;
}

function WorkspaceFiles({
  workspaceId,
  folder,
}: {
  workspaceId: string;
  folder: string;
}) {
  const queryClient = useQueryClient();
  const canWrite = useCanWrite(workspaceId);
  const list = useStoredFiles(workspaceId, folder);
  const [moving, setMoving] = useState<StoredItem | null>(null);
  const [deleting, setDeleting] = useState<StoredItem | null>(null);
  const empty = list.folders.length === 0 && list.files.length === 0;

  const refresh = () =>
    void queryClient.invalidateQueries({
      queryKey: storedFilesKey(workspaceId),
    });
  const upload = (files: File[]) =>
    startUploads(
      workspaceId,
      folder,
      files,
      new Set(list.files.map((file) => file.path)),
    );
  const uploadButton = canWrite ? <UploadButton onPick={upload} /> : undefined;

  return (
    <div className="flex min-w-0 flex-col gap-4">
      <Header workspaceId={workspaceId} action={uploadButton} />
      <Trail workspaceId={workspaceId} folder={folder} />
      <UploadList workspaceId={workspaceId} />
      {list.error != null ? (
        <Banner
          tone="danger"
          title="Couldn't load the files"
          onRetry={() => void list.refetch()}
        >
          {readRefusal(list.error).message}
        </Banner>
      ) : null}
      {list.isPending ? (
        <div className="flex flex-col gap-2" data-testid="files-loading">
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
        </div>
      ) : null}
      {list.isSuccess && empty ? (
        <EmptyState
          heading={folder ? "Nothing in this folder" : "No stored files yet"}
          guidance="Files kept here stay when the workspace's machine is stopped or replaced. Agents can add them too."
        />
      ) : null}
      {!empty ? (
        <FileTable
          workspaceId={workspaceId}
          folders={list.folders}
          files={list.files}
          canWrite={canWrite}
          onMove={setMoving}
          onDelete={setDeleting}
        />
      ) : null}
      {list.hasNextPage ? (
        <ShowMore
          busy={list.isFetching}
          byItself={list.error == null}
          onShow={list.fetchNextPage}
        />
      ) : null}
      {moving ? (
        <MoveDialog
          key={moving.path}
          workspaceId={workspaceId}
          item={moving}
          onClose={() => setMoving(null)}
          onTried={refresh}
        />
      ) : null}
      {deleting ? (
        <DeleteDialog
          key={deleting.path}
          workspaceId={workspaceId}
          item={deleting}
          onClose={() => setDeleting(null)}
          onTried={refresh}
        />
      ) : null}
    </div>
  );
}

function Header({
  workspaceId,
  action,
}: {
  workspaceId: string;
  action?: ReactNode;
}) {
  const navigate = useNavigate();
  const usage = useStoredFilesUsage(workspaceId).data;
  const rows = useWorkspaces().data?.items ?? [];
  const options = rows.flatMap(({ id, name }) =>
    id ? [{ value: id, label: name || id }] : [],
  );
  if (!options.some((option) => option.value === workspaceId)) {
    options.push({ value: workspaceId, label: workspaceId });
  }
  return (
    <header className="flex flex-wrap items-center gap-3">
      <h1 className="text-[18px] font-semibold text-text">Stored files</h1>
      <Select
        aria-label="Workspace"
        className="min-w-0 max-w-[240px]"
        value={workspaceId}
        options={options}
        onValueChange={(id) => navigate(filesHref(id))}
      />
      {usage ? (
        <p className="text-[13px] tabular-nums text-text-muted">
          {usage.files} {usage.files === 1 ? "file" : "files"},{" "}
          {formatSize(usage.bytes)}
        </p>
      ) : null}
      {action ? <div className="ml-auto">{action}</div> : null}
    </header>
  );
}

function Trail({
  workspaceId,
  folder,
}: {
  workspaceId: string;
  folder: string;
}) {
  if (!folder) return null;
  const names = folder.split("/");
  return (
    <nav
      aria-label="Folder"
      className="flex min-w-0 flex-wrap items-center gap-1 text-[13px] text-text-secondary"
    >
      <Link className="hover:text-text" to={filesHref(workspaceId)}>
        All files
      </Link>
      {names.map((name, i) => {
        const path = names.slice(0, i + 1).join("/");
        return (
          <Fragment key={path}>
            <span aria-hidden="true">/</span>
            {path === folder ? (
              <span aria-current="page" className="break-all text-text">
                {name}
              </span>
            ) : (
              <Link
                className="break-all hover:text-text"
                to={filesHref(workspaceId, path)}
              >
                {name}
              </Link>
            )}
          </Fragment>
        );
      })}
    </nav>
  );
}

// The next page comes when the end of the list is scrolled into view; the
// button is there for the keyboard and for when that did not happen. Busy while
// the list is read again too: asking for a page would cut that short.
function ShowMore({
  busy,
  byItself,
  onShow,
}: {
  busy: boolean;
  /** False after a failure: it would be asked again without end. */
  byItself: boolean;
  onShow: () => Promise<unknown>;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const end = ref.current;
    if (end == null || busy || !byItself) return;
    const seen = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) void onShow();
    });
    seen.observe(end);
    return () => seen.disconnect();
  }, [busy, byItself, onShow]);
  return (
    <div ref={ref} className="flex justify-center">
      <Button variant="ghost" busy={busy} onClick={() => void onShow()}>
        Show more
      </Button>
    </div>
  );
}

function DeleteDialog({
  workspaceId,
  item,
  onClose,
  onTried,
}: {
  workspaceId: string;
  item: StoredItem;
  onClose: () => void;
  /** Also after a failure: part of a folder may be gone. */
  onTried: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const remove = async () => {
    setBusy(true);
    setError(null);
    try {
      const { deleted } = await deleteStored(workspaceId, item);
      if (item.kind === "folder") {
        notifySuccess(`${deleted} ${deleted === 1 ? "file" : "files"} deleted`);
      }
      onClose();
    } catch (err) {
      setError(err);
      setBusy(false);
    }
    onTried();
  };
  return (
    <ConfirmDialog
      open
      onOpenChange={(open) => {
        // A refusal is shown here, so it stays until the answer is in.
        if (!open && !busy) onClose();
      }}
      title={`Delete ${baseName(item.path)}?`}
      description={
        item.kind === "folder"
          ? "Every file in this folder is deleted too, and their links stop working."
          : "Its link stops working."
      }
      confirmLabel="Delete"
      busy={busy}
      error={error}
      onConfirm={() => void remove()}
    />
  );
}
