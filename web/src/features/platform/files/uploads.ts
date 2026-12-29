import { create } from "zustand";
import { ApiError, apiUpload, readRefusal } from "@/api/client";
import { queryClient } from "@/api/query-client";
import { leaveGuard } from "@/lib/leave-guard";
import { storedFilesKey, storedFilesUrl } from "./use-stored-files";

// A browser keeps six connections to a server, and the page needs some itself.
const AT_ONCE = 3;

export interface Upload {
  id: number;
  workspaceId: string;
  path: string;
  file: File;
  overwrite: boolean;
  /** "taken": something is at the path already, and the person decides. */
  status: "waiting" | "sending" | "taken" | "failed";
  /** How much is sent, 0 to 1. */
  progress: number;
  problem: string | null;
}

/**
 * The uploads that are not done. They live outside the page, so they go on
 * while the person looks at another one. A finished upload leaves the list.
 */
export const useUploads = create<{ uploads: Upload[] }>(() => ({
  uploads: [],
}));

const running = new Map<number, AbortController>();
let lastId = 0;
/** Whose uploads these are. */
let owner: string | null = null;

export const inProgress = (u: Upload): boolean =>
  u.status === "waiting" || u.status === "sending";

/** All of it is sent, and the server puts it in place: too late to cancel. Were the connection to die now, the browser says so in its own time. */
export const isSaving = (u: Upload): boolean =>
  u.status === "sending" && u.progress === 1;

const guard = leaveGuard();
useUploads.subscribe(({ uploads }) => guard(uploads.some(inProgress)));

/** Names who is signed in: somebody else's uploads are dropped, never sent. */
export function claimUploads(person: string): void {
  if (owner !== null && owner !== person) {
    cancelUploads(useUploads.getState().uploads.map((u) => u.id));
  }
  owner = person;
}

/** Nobody is signed in: nothing more is sent until the person asks for it. */
export function stopUploads(): void {
  useUploads.setState(({ uploads }) => ({
    uploads: uploads.map((u) =>
      // The failed ones too: they may have failed because nobody was signed in.
      u.status === "taken"
        ? u
        : { ...u, status: "failed", problem: "You were signed out." },
    ),
  }));
  for (const stop of running.values()) stop.abort();
}

/** `taken` holds the paths known to exist: those are asked about first. */
export function startUploads(
  workspaceId: string,
  folder: string,
  files: readonly File[],
  taken: ReadonlySet<string>,
): void {
  const added = files.map((file): Upload => {
    const path = folder ? `${folder}/${file.name}` : file.name;
    const exists = taken.has(path);
    lastId += 1;
    return {
      id: lastId,
      workspaceId,
      path,
      file,
      overwrite: false,
      status: exists ? "taken" : "waiting",
      progress: 0,
      problem: exists ? "There is a file with this name." : null,
    };
  });
  useUploads.setState(({ uploads }) => ({ uploads: [...uploads, ...added] }));
  sendWaiting();
}

/** Send these again; with `replace`, over what is at their paths. */
export function sendAgain(ids: readonly number[], replace = false): void {
  useUploads.setState(({ uploads }) => ({
    uploads: uploads.map((u) =>
      ids.includes(u.id) && !running.has(u.id)
        ? { ...u, status: "waiting", overwrite: u.overwrite || replace }
        : u,
    ),
  }));
  sendWaiting();
}

export function cancelUploads(ids: readonly number[]): void {
  drop(ids);
  for (const id of ids) running.get(id)?.abort();
}

function drop(ids: readonly number[]): void {
  useUploads.setState(({ uploads }) => ({
    uploads: uploads.filter((u) => !ids.includes(u.id)),
  }));
}

function change(id: number, patch: Partial<Upload>): void {
  useUploads.setState(({ uploads }) => ({
    uploads: uploads.map((u) => (u.id === id ? { ...u, ...patch } : u)),
  }));
}

function sendWaiting(): void {
  for (const upload of useUploads.getState().uploads) {
    if (running.size >= AT_ONCE) return;
    if (upload.status === "waiting") void send(upload);
  }
}

async function send(upload: Upload): Promise<void> {
  const { id, workspaceId, path, file, overwrite } = upload;
  const stop = new AbortController();
  running.set(id, stop);
  change(id, { status: "sending", progress: 0, problem: null });
  try {
    await apiUpload(
      `${storedFilesUrl(workspaceId)}/content?path=${encodeURIComponent(path)}&overwrite=${overwrite}`,
      file,
      {
        signal: stop.signal,
        onProgress: (progress) => change(id, { progress }),
      },
    );
    drop([id]);
  } catch (err) {
    // Who stopped it has said what becomes of it.
    if (stop.signal.aborted) return;
    const taken = !overwrite && err instanceof ApiError && err.status === 409;
    change(id, {
      status: taken ? "taken" : "failed",
      problem: readRefusal(err).message,
    });
  } finally {
    running.delete(id);
    // One read of the list at a time while files keep arriving, and a last one after them.
    void queryClient.invalidateQueries(
      { queryKey: storedFilesKey(workspaceId) },
      {
        cancelRefetch: !useUploads
          .getState()
          .uploads.some(
            (u) => u.workspaceId === workspaceId && running.has(u.id),
          ),
      },
    );
    sendWaiting();
  }
}
