// The composer: one rounded card with the context line on its top edge. A single
// round action button morphs Send -> Stop while a turn runs, over an auto-growing
// textarea driven by CSS field-sizing (no JS height recalc per keystroke), a
// NON-hijacking "/" slash-command popover, and attachments (paperclip +
// drag-and-drop, both disabled on read-only workspaces).
import {
  useRef,
  useState,
  type CSSProperties,
  type DragEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { Paperclip, Send, Square, X } from "lucide-react";
import { Button, Tooltip, useToastStore } from "@/components/ui";
import { apiPost, apiPut } from "@/api/client";
import { sendOptimisticMessage } from "./session-store";
import {
  messageBoxId,
  NO_MESSAGE,
  useDrafts,
  type Attachment,
} from "../drafts";
import { cn } from "@/lib/cn";

interface SlashCommand {
  id: string;
  label: string;
  keywords: string[];
}

const SLASH_COMMANDS: SlashCommand[] = [
  { id: "new", label: "New session", keywords: ["new"] },
  { id: "compact", label: "Compact history", keywords: ["compact"] },
  { id: "trace", label: "Toggle trace", keywords: ["trace"] },
  { id: "stop", label: "Stop turn", keywords: ["stop"] },
];

// Does the current input open the slash popover? Only when it is "/" or a
// prefix of a command keyword - so "/etc/hosts" never hijacks the input.
function slashMatches(text: string): SlashCommand[] | null {
  if (!text.startsWith("/")) return null;
  const rest = text.slice(1).toLowerCase();
  if (rest === "") return SLASH_COMMANDS;
  const matches = SLASH_COMMANDS.filter((c) =>
    c.keywords.some((k) => k.startsWith(rest)),
  );
  return matches.length > 0 ? matches : null;
}

export interface ComposerProps {
  wid: string;
  sid: string;
  readOnly: boolean;
  running: boolean;
  onNewSession: () => void;
  onToggleTrace: () => void;
  /** Drawn on the box's top edge. */
  contextLine?: ReactNode;
  /** The agent and model pill. */
  agentPicker?: ReactNode;
  /** A compaction from the slash menu finished. */
  onCompacted?: () => void;
  /** Whom the message goes to, where more than one session is on the screen. */
  to?: string;
}

export function Composer({
  wid,
  sid,
  readOnly,
  running,
  onNewSession,
  onToggleTrace,
  contextLine,
  agentPicker,
  onCompacted,
  to,
}: ComposerProps) {
  const pushToast = useToastStore((s) => s.push);
  // The unsent message is kept per session: this box is reused between them.
  const { text, attachments } = useDrafts((s) => s.messages[sid] ?? NO_MESSAGE);
  const editMessage = useDrafts((s) => s.editMessage);
  const setText = (value: string): void =>
    editMessage(sid, (d) => ({ ...d, text: value }));
  const setAttachments = (edit: (prev: Attachment[]) => Attachment[]): void =>
    editMessage(sid, (d) => ({ ...d, attachments: edit(d.attachments) }));
  const [slashOpen, setSlashOpen] = useState(false);
  const [sending, setSending] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const uploading = attachments.some((a) => a.status === "uploading");
  const canSend =
    !readOnly &&
    !sending &&
    !uploading &&
    (text.trim() !== "" || attachments.length > 0);

  const closeSlash = (): void => setSlashOpen(false);

  const runSlash = (cmd: SlashCommand): void => {
    closeSlash();
    setText("");
    if (cmd.id === "new") onNewSession();
    else if (cmd.id === "trace") onToggleTrace();
    else if (cmd.id === "compact") {
      void apiPost(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/compact`,
        {},
      )
        .then(() => {
          onCompacted?.();
          pushToast({ tone: "success", message: "History compacted" });
        })
        .catch(() =>
          pushToast({ tone: "error", message: "Could not compact history" }),
        );
    } else if (cmd.id === "stop") {
      void apiPost(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/interrupt`,
        {},
      )
        .then(() => pushToast({ tone: "success", message: "Turn stopped" }))
        .catch(() =>
          pushToast({ tone: "error", message: "Could not stop the turn" }),
        );
    }
  };

  const onChange = (value: string): void => {
    setText(value);
    // The popover opens only while the input is a command prefix; typing a
    // non-matching path like "/etc/hosts" closes it WITHOUT touching the text.
    setSlashOpen(slashMatches(value) != null);
  };

  const uploadFiles = (files: File[]): void => {
    if (readOnly) return;
    for (const file of files) {
      const id = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const path = `uploads/${id}-${file.name}`;
      const isImage = file.type.startsWith("image/");
      setAttachments((prev) => [
        ...prev,
        { id, name: file.name, path, isImage, status: "uploading" },
      ]);
      const reader = new FileReader();
      reader.onload = () => {
        const result = typeof reader.result === "string" ? reader.result : "";
        const b64 = result.split(",")[1] ?? "";
        void apiPut(
          `/workspaces/${encodeURIComponent(wid)}/files?path=${encodeURIComponent(path)}`,
          { content: b64, encoding: "base64" },
        )
          .then(() =>
            setAttachments((prev) =>
              prev.map((a) => (a.id === id ? { ...a, status: "done" } : a)),
            ),
          )
          .catch(() => {
            setAttachments((prev) =>
              prev.map((a) => (a.id === id ? { ...a, status: "failed" } : a)),
            );
            pushToast({
              tone: "error",
              message: `Attach failed: ${file.name}`,
            });
          });
      };
      reader.readAsDataURL(file);
    }
  };

  const doSend = async (steerText: string): Promise<void> => {
    if (sending) return;
    setSending(true);
    const ready = attachments.filter((a) => a.status === "done");
    try {
      const res = await sendOptimisticMessage(wid, sid, {
        text: steerText,
        attachments: ready.map((a) => ({ path: a.path })),
      });
      const dropped = res.dropped_attachments;
      if (Array.isArray(dropped) && dropped.length > 0) {
        pushToast({
          tone: "info",
          message: `${dropped.length} attachment${dropped.length > 1 ? "s" : ""} could not be read by the model`,
        });
      }
      // The box stayed open: drop what it held at Send, keep what was added since.
      editMessage(sid, (d) => ({
        text: d.text.startsWith(steerText)
          ? d.text.slice(steerText.length)
          : d.text,
        attachments: d.attachments.filter(
          (a) => !attachments.some((held) => held.id === a.id),
        ),
      }));
      closeSlash();
    } catch {
      // sendOptimisticMessage already marked the row failed with Retry/Dismiss.
    } finally {
      setSending(false);
    }
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>): void => {
    if (slashOpen && e.key === "Escape") {
      e.preventDefault();
      closeSlash();
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (canSend) void doSend(text);
    }
  };

  const onDrop = (e: DragEvent<HTMLDivElement>): void => {
    e.preventDefault();
    if (readOnly) return;
    const files = Array.from(e.dataTransfer.files);
    if (files.length > 0) uploadFiles(files);
  };

  const primaryLabel = running ? "Stop" : "Send";
  const slash = slashOpen ? slashMatches(text) : null;

  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: a drag-and-drop zone needs drop handlers on its container; no semantic element models one
    <div
      className="shrink-0 p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))]"
      onDragOver={(e) => e.preventDefault()}
      onDrop={onDrop}
      data-testid="composer"
    >
      {slash != null ? (
        <div
          className="mb-2 rounded-md border border-border-subtle bg-bg-elev p-1"
          data-testid="slash-popover"
        >
          {slash.map((cmd) => (
            <button
              key={cmd.id}
              type="button"
              onClick={() => runSlash(cmd)}
              className="block min-h-[44px] w-full rounded px-3 py-1.5 text-left text-[13px] text-text hover:bg-bg-hover sm:min-h-0"
            >
              {cmd.label}
            </button>
          ))}
        </div>
      ) : null}

      {contextLine}
      <div className="rounded-2xl border border-border-subtle bg-bg-2 focus-within:border-accent focus-within:ring-1 focus-within:ring-accent">
        {attachments.length > 0 ? (
          <div className="flex flex-wrap gap-1 px-3 pt-3">
            {attachments.map((a) => (
              <span
                key={a.id}
                className="inline-flex items-center gap-1 rounded bg-bg-1 px-2 py-0.5 font-mono text-xs text-text-secondary"
              >
                {a.isImage ? "Image · Vision" : `File · ${a.path}`}
                {a.status === "uploading" ? (
                  <span className="text-text-muted">uploading</span>
                ) : null}
                {a.status === "failed" ? (
                  <span className="text-danger">failed</span>
                ) : null}
                <button
                  type="button"
                  aria-label={`Remove ${a.name}`}
                  onClick={() =>
                    setAttachments((prev) => prev.filter((x) => x.id !== a.id))
                  }
                  className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded p-0.5 hover:bg-bg-hover sm:min-h-0 sm:min-w-0"
                >
                  <X aria-hidden="true" size={11} />
                </button>
              </span>
            ))}
          </div>
        ) : null}

        <textarea
          ref={textareaRef}
          id={messageBoxId(sid)}
          value={text}
          disabled={readOnly}
          aria-label="Message"
          placeholder={
            readOnly
              ? "This workspace is read-only"
              : to
                ? `Message ${to}`
                : "Send a message"
          }
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={onKeyDown}
          rows={1}
          // The card draws the focus ring; the important modifier beats the unlayered global outline.
          className={cn(
            "block w-full resize-none bg-transparent px-4 pt-3 pb-1 text-[14px] text-text placeholder:text-text-muted focus-visible:outline-none!",
            "max-h-[176px] min-h-[38px] overflow-y-auto",
            readOnly && "cursor-not-allowed opacity-60",
          )}
          style={{ fieldSizing: "content" } as CSSProperties}
          data-testid="composer-input"
        />

        <div className="flex items-center gap-2 p-2">
          <div className="min-w-0 flex-1">{agentPicker}</div>
          <button
            type="button"
            aria-label="Attach files"
            disabled={readOnly}
            onClick={() => fileInputRef.current?.click()}
            className={cn(
              "flex items-center justify-center rounded-full p-2 text-text-muted hover:bg-bg-hover hover:text-text max-sm:min-h-[44px] max-sm:min-w-[44px]",
              readOnly && "cursor-not-allowed opacity-50",
            )}
            data-testid="attach-button"
          >
            <Paperclip aria-hidden="true" size={16} />
          </button>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            hidden
            onChange={(e) => {
              const files = Array.from(e.target.files ?? []);
              if (files.length > 0) uploadFiles(files);
              e.target.value = "";
            }}
          />
          {running && text.trim() !== "" ? (
            <Tooltip content="Runs after the current step">
              <Button
                variant="secondary"
                size="md"
                busy={sending}
                onClick={() => void doSend(text)}
                data-testid="queue-followup"
              >
                Queue follow-up
              </Button>
            </Tooltip>
          ) : null}
          <Button
            variant="primary"
            size="icon"
            className="shrink-0 rounded-full"
            aria-label={primaryLabel}
            busy={sending}
            blocked={readOnly || (!running && !canSend)}
            onClick={() => {
              if (running) {
                void apiPost(
                  `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/interrupt`,
                  {},
                )
                  .then(() =>
                    pushToast({ tone: "success", message: "Turn stopped" }),
                  )
                  .catch(() =>
                    pushToast({
                      tone: "error",
                      message: "Could not stop the turn",
                    }),
                  );
              } else if (canSend) {
                void doSend(text);
              }
            }}
            data-testid="composer-primary"
          >
            {sending ? null : running ? (
              <Square aria-hidden="true" size={14} />
            ) : (
              <Send aria-hidden="true" size={16} />
            )}
          </Button>
        </div>
      </div>
    </div>
  );
}
