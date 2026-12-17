import { Banner, Button, Dialog } from "@/components/ui";
import { readRefusal } from "@/api/client";
import type { ReactNode } from "react";

export interface ConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: string;
  confirmLabel: string;
  /** Work in flight: the button shows a spinner and stays focusable. */
  busy?: boolean;
  /** A refusal from the server: shown inline, the dialog stays open. */
  error?: unknown;
  onConfirm: () => void;
  /** Extra body (for example a list of ids). */
  children?: ReactNode;
}

// The ONE destructive-action confirmation across the platform: busy keeps
// focus on the confirm button, a refusal renders inline without closing,
// and the caller keeps its input because nothing was dismissed.
export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel,
  busy,
  error,
  onConfirm,
  children,
}: ConfirmDialogProps) {
  const refusal = error != null ? readRefusal(error) : null;
  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title={title}
      description={description}
    >
      {children}
      {refusal ? (
        <div className="mt-3">
          <Banner
            tone="danger"
            title={refusal.message}
            requestId={refusal.requestId}
          >
            {refusal.sentence !== refusal.message
              ? refusal.sentence
              : undefined}
          </Banner>
        </div>
      ) : null}
      <div className="mt-4 flex justify-end gap-2">
        <Button
          variant="ghost"
          onClick={() => onOpenChange(false)}
          aria-disabled={busy ? true : undefined}
        >
          Cancel
        </Button>
        <Button variant="danger" busy={busy} onClick={onConfirm}>
          {confirmLabel}
        </Button>
      </div>
    </Dialog>
  );
}
