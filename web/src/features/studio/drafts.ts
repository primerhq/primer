// Unsaved work, held in memory: a file's editor and a session's message box are
// built anew whenever their tab or session is shown again. Nothing here survives
// a reload, so the browser asks first while a file is unsaved.
import { create } from "zustand";

/** A file's editor buffer. Both panes of a split show the same one. */
export interface FileBuffer {
  text: string;
  /** What the buffer was edited from, or was last saved as. */
  saved: string;
  etag: string | null;
}

export interface Attachment {
  id: string;
  name: string;
  path: string;
  isImage: boolean;
  status: "uploading" | "done" | "failed";
}

export interface MessageDraft {
  text: string;
  attachments: Attachment[];
}

export const NO_MESSAGE: MessageDraft = { text: "", attachments: [] };

interface DraftsState {
  owner: string | null;
  files: Record<string, FileBuffer>;
  messages: Record<string, MessageDraft>;
  putFile: (key: string, buffer: FileBuffer) => void;
  dropFiles: (keys: string[]) => void;
  editMessage: (
    sid: string,
    edit: (draft: MessageDraft) => MessageDraft,
  ) => void;
  /** Names whose work this is: a different user gets none of it. */
  claim: (owner: string) => void;
}

export function fileKey(workspaceId: string, path: string): string {
  return `${workspaceId}:${path}`;
}

export function isUnsaved(buffer: FileBuffer | undefined): boolean {
  return buffer != null && buffer.text !== buffer.saved;
}

function without<T>(
  record: Record<string, T>,
  keys: string[],
): Record<string, T> {
  return Object.fromEntries(
    Object.entries(record).filter(([key]) => !keys.includes(key)),
  );
}

export const useDrafts = create<DraftsState>((set) => ({
  owner: null,
  files: {},
  messages: {},
  putFile: (key, buffer) =>
    set((s) => {
      const held = s.files[key];
      // Unchanged tells nobody, so two panes mirroring each other come to rest.
      if (
        held?.text === buffer.text &&
        held.saved === buffer.saved &&
        held.etag === buffer.etag
      ) {
        return s;
      }
      return { files: { ...s.files, [key]: buffer } };
    }),
  dropFiles: (keys) => set((s) => ({ files: without(s.files, keys) })),
  editMessage: (sid, edit) =>
    set((s) => {
      const next = edit(s.messages[sid] ?? NO_MESSAGE);
      const empty = next.text === "" && next.attachments.length === 0;
      return {
        messages: empty
          ? without(s.messages, [sid])
          : { ...s.messages, [sid]: next },
      };
    }),
  claim: (owner) =>
    set((s) =>
      s.owner === null || s.owner === owner
        ? { owner }
        : { owner, files: {}, messages: {} },
    ),
}));

function askBeforeLeaving(event: BeforeUnloadEvent): void {
  event.preventDefault();
  event.returnValue = "";
}

// Listening only while there is something to lose.
let asking = false;
useDrafts.subscribe(({ files }) => {
  const unsaved = Object.values(files).some(isUnsaved);
  if (unsaved === asking) return;
  asking = unsaved;
  if (unsaved) window.addEventListener("beforeunload", askBeforeLeaving);
  else window.removeEventListener("beforeunload", askBeforeLeaving);
});
