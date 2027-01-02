// The file viewer: a lazy CodeMirror 6 editor for text files, an image
// preview for images, and a calm binary info card for everything else.
// Read-only workspaces get a strictly read-only editor (EditorState.readOnly,
// Save hidden, a quiet "Read-only" badge). Markdown and HTML files get a Code |
// Preview toggle, .mdx files one that opens on the preview, .todo files a
// List | Code one that opens on the list and follows the agents. What an .mdx
// or HTML file holds runs in the sealed frame only. Saves carry the read's etag
// (a 412 means the file changed on disk); dirty state syncs into the tabs store
// (which also promotes the tab: an edit is never ephemeral). The buffer lives in
// ../drafts, so it outlives the editor, which is gone whenever another tab is
// shown.
import { useCallback, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { EditorState, Transaction, type Extension } from "@codemirror/state";
import { EditorView, keymap, lineNumbers } from "@codemirror/view";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import {
  syntaxHighlighting,
  defaultHighlightStyle,
} from "@codemirror/language";
import { javascript } from "@codemirror/lang-javascript";
import { python } from "@codemirror/lang-python";
import { json } from "@codemirror/lang-json";
import { markdown } from "@codemirror/lang-markdown";
import { css } from "@codemirror/lang-css";
import { html } from "@codemirror/lang-html";
import { sql } from "@codemirror/lang-sql";
import { yaml } from "@codemirror/lang-yaml";
import {
  Badge,
  Banner,
  Button,
  Skeleton,
  useToastStore,
} from "@/components/ui";
import { ApiError, apiGet, apiPut, readRefusal } from "@/api/client";
import { UNANNOUNCED_POLL_MS } from "@/api/event-stream";
import { formatSize } from "@/lib/format-size";
import { useCanWrite } from "../use-can-write";
import { SealedPage } from "../session/LiveBlock";
import { MdxPreview } from "./MdxPreview";
import { MarkdownRenderer } from "../session/MarkdownRenderer";
import { useTabsStore, tabIdFor } from "../tabs/tabs-store";
import { fileKey, isUnsaved, useDrafts } from "../drafts";
import { isTodoPath } from "../todos/todo-format";
import { TodoFileView } from "../todos/TodoFileView";
import { useToolResultRefresh } from "../todos/use-tool-result-refresh";

interface FileReadResponse {
  path: string;
  encoding: "text" | "base64";
  content: string;
  size_bytes: number;
  mtime?: number | null;
  mtime_iso?: string | null;
  etag?: string | null;
}

interface FileContent {
  mode: "text" | "image" | "binary";
  content: string;
  sizeBytes: number;
  etag: string | null;
}

const IMAGE_EXTS = new Set(["png", "jpg", "jpeg", "gif", "webp"]);
const IMAGE_MIME: Record<string, string> = {
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  gif: "image/gif",
  webp: "image/webp",
};

// The files with a preview, by what their preview is.
type Drawn = "Markdown" | "MDX" | "HTML";
const DRAWN: Record<string, Drawn | undefined> = {
  md: "Markdown",
  markdown: "Markdown",
  mdx: "MDX",
  html: "HTML",
  htm: "HTML",
};

function extOf(path: string): string {
  const dot = path.lastIndexOf(".");
  return dot < 0 ? "" : path.slice(dot + 1).toLowerCase();
}

function languageExtension(ext: string): Extension | null {
  switch (ext) {
    case "ts":
    case "tsx":
    case "js":
    case "jsx":
    case "mjs":
    case "cjs":
      return javascript({
        typescript: ext === "ts" || ext === "tsx" || ext === "mjs",
        jsx: ext === "tsx" || ext === "jsx",
      });
    case "py":
      return python();
    case "json":
      return json();
    case "md":
    case "markdown":
    case "mdx":
      return markdown();
    case "css":
      return css();
    case "html":
    case "htm":
      return html();
    case "sql":
      return sql();
    case "yml":
    case "yaml":
      return yaml();
    default:
      return null;
  }
}

// The editor theme rides the app's own OKLCH tokens; the CSS variables
// resolve per data-theme, so one theme serves light and dark alike.
const editorTheme = EditorView.theme({
  "&": {
    backgroundColor: "var(--bg)",
    color: "var(--text)",
    height: "100%",
    fontFamily: "var(--font-mono)",
    fontSize: "13px",
  },
  ".cm-content": {
    caretColor: "var(--accent)",
    fontFamily: "var(--font-mono)",
  },
  ".cm-cursor": { borderLeftColor: "var(--accent)" },
  ".cm-gutters": {
    backgroundColor: "var(--bg-1)",
    color: "var(--text-muted)",
    border: "none",
  },
  ".cm-activeLine": { backgroundColor: "var(--accent-dim)" },
  ".cm-activeLineGutter": { backgroundColor: "var(--accent-dim)" },
  ".cm-selectionBackground": { backgroundColor: "var(--accent-dim)" },
  "&.cm-focused .cm-selectionBackground": {
    backgroundColor: "var(--accent-dim)",
  },
  "&.cm-focused": { outline: "none" },
});

export interface FileViewerProps {
  wid: string;
  path: string;
}

export function FileViewer({ wid, path }: FileViewerProps) {
  const ext = extOf(path);
  const isImage = IMAGE_EXTS.has(ext);
  const isTodo = isTodoPath(path);
  const canWrite = useCanWrite(wid);

  // The read: images always go base64; text files try UTF-8 and fall back to
  // base64 when the server answers 400 (the bytes are not valid UTF-8).
  const contentQuery = useQuery({
    queryKey: ["file-content", wid, path, isImage ? "base64" : "text"],
    // A list changes under the reader: read it when shown again, and on the
    // clock for what no tool made (a terminal, another console).
    ...(isTodo
      ? { staleTime: 0, refetchInterval: UNANNOUNCED_POLL_MS }
      : undefined),
    queryFn: async ({ signal }): Promise<FileContent> => {
      const base = `/workspaces/${encodeURIComponent(wid)}/files/read?path=${encodeURIComponent(path)}`;
      const toContent = (
        d: FileReadResponse,
        mode: FileContent["mode"],
      ): FileContent => ({
        mode,
        content: d.content,
        sizeBytes: d.size_bytes,
        etag: d.etag ?? null,
      });
      if (isImage) {
        return toContent(
          await apiGet<FileReadResponse>(`${base}&encoding=base64`, { signal }),
          "image",
        );
      }
      try {
        return toContent(
          await apiGet<FileReadResponse>(base, { signal }),
          "text",
        );
      } catch (err) {
        if (err instanceof ApiError && err.status === 400) {
          return toContent(
            await apiGet<FileReadResponse>(`${base}&encoding=base64`, {
              signal,
            }),
            "binary",
          );
        }
        throw err;
      }
    },
  });

  const data = contentQuery.data ?? null;
  const downloadUrl = `/v1/workspaces/${encodeURIComponent(wid)}/files/download?path=${encodeURIComponent(path)}`;

  if (contentQuery.isPending) {
    return (
      <div className="flex flex-col gap-2 p-4" data-testid="file-loading">
        <Skeleton className="h-5 w-1/3" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-2/3" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-1/2" />
      </div>
    );
  }
  // A list re-reads itself: a read that fails for a moment keeps it on screen,
  // while a file that is gone still says so.
  const keepList =
    isTodo &&
    !(
      contentQuery.error instanceof ApiError &&
      contentQuery.error.status === 404
    );
  if (data == null || (contentQuery.error != null && !keepList)) {
    return (
      <div className="p-4">
        <Banner
          tone="danger"
          title="Could not read the file"
          onRetry={() => void contentQuery.refetch()}
        >
          {readRefusal(contentQuery.error).message}
        </Banner>
      </div>
    );
  }

  if (data.mode === "image") {
    return (
      <div className="flex h-full flex-col gap-3 overflow-auto p-4">
        <div className="flex items-center gap-2">
          <span className="truncate font-mono text-[13px] text-text-secondary">
            {path}
          </span>
          <span className="text-[12px] tabular-nums text-text-muted">
            {formatSize(data.sizeBytes)}
          </span>
          <a
            href={downloadUrl}
            download
            className="ml-auto rounded-md border border-border-control px-3 py-1 text-[13px] text-text-secondary hover:bg-bg-hover"
          >
            Download
          </a>
        </div>
        <img
          src={`data:${IMAGE_MIME[ext] ?? "image/png"};base64,${data.content}`}
          alt={path}
          className="max-w-full rounded-md border border-border-subtle"
          data-testid="file-image"
        />
      </div>
    );
  }

  if (data.mode === "binary") {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <div className="max-w-[420px] rounded-lg border border-border-subtle bg-bg-elev p-6 text-center">
          <p className="text-[15px] font-medium text-text">Binary file</p>
          <p className="mt-2 text-[13px] text-text-secondary">
            {path} is not text, so there is nothing to edit here.
          </p>
          <p className="mt-1 text-[13px] tabular-nums text-text-muted">
            {formatSize(data.sizeBytes)}
          </p>
          <a
            href={downloadUrl}
            download
            className="mt-4 inline-block rounded-md bg-accent px-4 py-2 text-[13px] font-medium text-accent-fg hover:bg-accent-hover"
          >
            Download
          </a>
        </div>
      </div>
    );
  }

  return (
    <TextEditor
      wid={wid}
      path={path}
      initial={data}
      canWrite={canWrite}
      drawn={DRAWN[ext]}
      downloadUrl={downloadUrl}
      onReload={async () => {
        const read = await contentQuery.refetch();
        return read.isError ? null : (read.data ?? null);
      }}
    />
  );
}

// ---- the editable text surface ------------------------------------------------

function TextEditor({
  wid,
  path,
  initial,
  canWrite,
  drawn,
  downloadUrl,
  onReload,
}: {
  wid: string;
  path: string;
  initial: FileContent;
  canWrite: boolean;
  /** What its preview is; none for a file that is only code. */
  drawn: Drawn | undefined;
  downloadUrl: string;
  /** A fresh read of the file, or null when it could not be read. */
  onReload: () => Promise<FileContent | null>;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  const savedRef = useRef<string>(initial.content);
  const etagRef = useRef<string | null>(initial.etag);
  const dirtyRef = useRef(false);
  const loadedKeyRef = useRef<string | null>(null);
  // The save shortcut binding captures this ref's CURRENT function, so the
  // keymap never rides a stale closure.
  const saveRef = useRef<() => void>(() => undefined);
  const [dirty, setDirty] = useState(false);
  const isTodo = isTodoPath(path);
  const [shown, setShown] = useState<"code" | "preview">(
    isTodo || drawn === "MDX" ? "preview" : "code",
  );
  const previewing = (drawn != null || isTodo) && shown === "preview";
  const [docText, setDocText] = useState(initial.content);
  const [conflict, setConflict] = useState(false);
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);
  const key = fileKey(wid, path);
  // Never over unsaved text: the save's etag owns that conflict.
  useToolResultRefresh(wid, () => void onReload(), isTodo && !dirty);

  // The one place that says what the buffer holds and whether it is unsaved.
  const track = useCallback(
    (text: string): void => {
      useDrafts.getState().putFile(key, {
        text,
        saved: savedRef.current,
        etag: etagRef.current,
      });
      const isDirty = text !== savedRef.current;
      if (isDirty === dirtyRef.current) return;
      dirtyRef.current = isDirty;
      setDirty(isDirty);
      const tabId = tabIdFor("file", wid, path);
      if (tabId != null) useTabsStore.getState().setTabDirty(tabId, isDirty);
    },
    [key, wid, path],
  );

  const saveMutation = useMutation({
    mutationFn: async (content: string) => {
      // Saving again under "Changed on disk" is how the person says: replace
      // it. Without the etag the server writes whatever is there.
      const etag = conflict ? null : etagRef.current;
      const url = `/workspaces/${encodeURIComponent(wid)}/files?path=${encodeURIComponent(path)}${
        etag != null ? `&etag=${encodeURIComponent(etag)}` : ""
      }`;
      await apiPut(url, { content, encoding: "text" });
    },
    onSuccess: (_data, content) => {
      savedRef.current = content;
      // It may have been typed in since Save, and this editor may be gone.
      track(
        viewRef.current?.state.doc.toString() ??
          useDrafts.getState().files[key]?.text ??
          content,
      );
      setConflict(false);
      void queryClient.invalidateQueries({
        queryKey: ["file-content", wid, path],
      });
      void queryClient.invalidateQueries({ queryKey: ["files", wid] });
      void queryClient.invalidateQueries({ queryKey: ["todos", wid] });
      pushToast({ tone: "success", message: "File saved" });
    },
    onError: (err: unknown) => {
      if (err instanceof ApiError && err.status === 412) {
        setConflict(true);
      } else {
        pushToast({ tone: "error", message: readRefusal(err).message });
      }
    },
  });

  const save = (): void => {
    const view = viewRef.current;
    if (view == null || !canWrite || saveMutation.isPending) return;
    saveMutation.mutate(view.state.doc.toString());
  };
  saveRef.current = save;

  // Takes what the disk holds into the buffer (and so into both panes). Asked
  // of the server each time: the query may already hold the new content.
  const reload = async (): Promise<void> => {
    const fresh = await onReload();
    if (fresh == null) {
      pushToast({ tone: "error", message: "Could not reload the file" });
      return;
    }
    setConflict(false);
    savedRef.current = fresh.content;
    etagRef.current = fresh.etag;
    track(fresh.content);
  };

  const revert = (): void => {
    const view = viewRef.current;
    if (view == null) return;
    view.dispatch({
      changes: { from: 0, to: view.state.doc.length, insert: savedRef.current },
    });
  };

  // Mount/rebuild the editor per file identity (path + write mode), from the
  // held buffer when it is unsaved. A refetch that lands new content for the
  // SAME clean file adopts it silently; a dirty buffer is kept (the etag save
  // discipline owns the conflict).
  const mountKey = `${wid}:${path}:${canWrite ? "w" : "r"}`;
  useEffect(() => {
    const host = hostRef.current;
    if (host == null) return undefined;
    const mounted = viewRef.current;
    if (loadedKeyRef.current === mountKey && mounted != null) {
      if (initial.content === savedRef.current) {
        // The disk holds what was edited from (our own save): save over it.
        // Nothing is replaced, so undo keeps its steps.
        etagRef.current = initial.etag;
        track(mounted.state.doc.toString());
      } else if (!dirtyRef.current) {
        // Baseline first: the change is reported as it is dispatched.
        savedRef.current = initial.content;
        etagRef.current = initial.etag;
        mounted.dispatch({
          changes: {
            from: 0,
            to: mounted.state.doc.length,
            insert: initial.content,
          },
          // Undo must not bring back the old text under the new etag: a save
          // would then drop what the disk held.
          annotations: Transaction.addToHistory.of(false),
        });
      }
      return undefined;
    }
    loadedKeyRef.current = mountKey;
    const buffer = useDrafts.getState().files[key];
    const held = isUnsaved(buffer) ? buffer : undefined;
    savedRef.current = held?.saved ?? initial.content;
    // An old etag makes the save refuse a file that changed underneath.
    etagRef.current =
      held != null && held.saved !== initial.content ? held.etag : initial.etag;
    const doc = held?.text ?? initial.content;
    dirtyRef.current = false;
    setDirty(false);
    setDocText(doc);
    viewRef.current?.destroy();
    const lang = languageExtension(extOf(path));
    const extensions: Extension[] = [
      lineNumbers(),
      history(),
      keymap.of([
        {
          key: "Mod-s",
          preventDefault: true,
          run: () => {
            saveRef.current();
            return true;
          },
        },
        ...defaultKeymap,
        ...historyKeymap,
      ]),
      syntaxHighlighting(defaultHighlightStyle, { fallback: true }),
      editorTheme,
      EditorView.lineWrapping,
      EditorView.updateListener.of((update) => {
        if (!update.docChanged) return;
        const text = update.state.doc.toString();
        setDocText(text);
        track(text);
      }),
    ];
    if (lang != null) extensions.push(lang);
    if (!canWrite) extensions.push(EditorState.readOnly.of(true));
    const view = new EditorView({
      state: EditorState.create({ doc, extensions }),
      parent: host,
    });
    viewRef.current = view;
    if (held != null) track(held.text);
    return undefined;
  }, [mountKey, initial.content, initial.etag, key, path, canWrite, track]);

  // The same file in the other pane of a split is the same buffer.
  useEffect(
    () =>
      useDrafts.subscribe((state, previous) => {
        const buffer = state.files[key];
        const before = previous.files[key];
        const view = viewRef.current;
        if (buffer == null || buffer === before) return;
        // Saved or reloaded, here or in the other pane: the warning is settled.
        if (buffer.saved !== before?.saved || buffer.etag !== before.etag) {
          setConflict(false);
        }
        if (view == null) return;
        // A new etag comes with text read from the disk: no edit to undo.
        const typed = buffer.etag === etagRef.current;
        savedRef.current = buffer.saved;
        etagRef.current = buffer.etag;
        const doc = view.state.doc.toString();
        if (doc === buffer.text) track(doc);
        else {
          view.dispatch({
            changes: { from: 0, to: doc.length, insert: buffer.text },
            annotations: Transaction.addToHistory.of(typed),
          });
        }
      }),
    [key, track],
  );

  // Destroy whatever view is alive on unmount, whenever that happens.
  useEffect(
    () => () => {
      viewRef.current?.destroy();
      viewRef.current = null;
    },
    [],
  );

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="file-editor">
      <div className="flex shrink-0 items-center gap-2 border-b border-border-subtle px-3 py-2">
        <span className="truncate font-mono text-[13px] text-text-secondary">
          {path}
        </span>
        {!canWrite ? <Badge tone="neutral">Read-only</Badge> : null}
        {drawn != null || isTodo ? (
          <fieldset
            aria-label={isTodo ? "To-do list view" : `${drawn} view`}
            className="m-0 flex min-w-0 overflow-hidden rounded-md border border-border-control p-0"
          >
            {(isTodo || drawn === "MDX"
              ? (["preview", "code"] as const)
              : (["code", "preview"] as const)
            ).map((mode) => (
              <button
                key={mode}
                type="button"
                aria-pressed={shown === mode}
                onClick={() => setShown(mode)}
                className={
                  shown === mode
                    ? "bg-accent-dim px-3 py-1 text-[12px] text-accent"
                    : "px-3 py-1 text-[12px] text-text-muted hover:bg-bg-hover"
                }
              >
                {mode === "code" ? "Code" : isTodo ? "List" : "Preview"}
              </button>
            ))}
          </fieldset>
        ) : null}
        <span className="flex-1" />
        <a
          href={downloadUrl}
          download
          className="rounded-md px-2 py-1 text-[13px] text-text-secondary hover:bg-bg-hover"
        >
          Download
        </a>
        {canWrite ? (
          <>
            <Button
              variant="ghost"
              size="sm"
              onClick={revert}
              disabled={!dirty}
              data-testid="file-revert"
            >
              Revert
            </Button>
            <Button
              variant="primary"
              size="sm"
              busy={saveMutation.isPending}
              blocked={!dirty}
              onClick={save}
              data-testid="file-save"
            >
              Save
            </Button>
          </>
        ) : null}
      </div>
      {conflict ? (
        <div className="p-3 pb-0">
          <Banner
            tone="warn"
            title="Changed on disk"
            retryLabel="Reload"
            onRetry={() => void reload()}
          >
            The file changed on disk since you opened it. Reload drops your
            changes and shows the version on disk. Save again replaces the
            version on disk with yours.
          </Banner>
        </div>
      ) : null}
      <div className="min-h-0 flex-1">
        <div
          ref={hostRef}
          className="h-full"
          data-testid="cm-host"
          hidden={previewing}
        />
        {previewing && isTodo ? (
          <TodoFileView wid={wid} path={path} text={docText} />
        ) : null}
        {previewing && drawn === "Markdown" ? (
          <div className="h-full overflow-auto p-4" data-testid="md-preview">
            <MarkdownRenderer source={docText} />
          </div>
        ) : null}
        {previewing && drawn === "MDX" ? <MdxPreview source={docText} /> : null}
        {previewing && drawn === "HTML" ? (
          <div className="flex h-full flex-col">
            <p className="shrink-0 px-3 py-1 text-[12px] text-text-muted">
              Shown on its own: nothing it loads from other files or addresses.
            </p>
            <div className="min-h-0 flex-1">
              <SealedPage source={docText} html />
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
