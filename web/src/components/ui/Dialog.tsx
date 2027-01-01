import * as DialogPrimitive from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

export interface DialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: ReactNode;
  children?: ReactNode;
  className?: string;
  onEscapeKeyDown?: (event: KeyboardEvent) => void;
}

// Radix Dialog: backdrop scrim, centered elevated panel, explicit Close,
// Escape and outside-click dismiss, focus trap + focus restoration.
export function Dialog({
  open,
  onOpenChange,
  title,
  description,
  children,
  className,
  onEscapeKeyDown,
}: DialogProps) {
  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal container={document.body}>
        <DialogPrimitive.Overlay
          className="primer-scrim fixed inset-0 bg-[var(--scrim)]"
          style={{ zIndex: "var(--z-modal)" }}
        />
        <DialogPrimitive.Content
          onEscapeKeyDown={onEscapeKeyDown}
          className={cn(
            "primer-dialog fixed left-1/2 top-1/2 w-[min(92vw,480px)] -translate-x-1/2 -translate-y-1/2",
            "max-h-[92dvh] overflow-y-auto",
            "rounded-lg border border-border-subtle bg-bg-elev p-5 shadow-[var(--shadow-elev)]",
            className,
          )}
          style={{ zIndex: "var(--z-modal)" }}
        >
          <DialogPrimitive.Title className="text-[15px] font-semibold text-text">
            {title}
          </DialogPrimitive.Title>
          {description ? (
            <DialogPrimitive.Description className="mt-1 text-[13px] text-text-secondary">
              {description}
            </DialogPrimitive.Description>
          ) : null}
          <div className="mt-3">{children}</div>
          <DialogPrimitive.Close
            aria-label="Close"
            className="absolute right-3 top-3 rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-text"
          >
            <X aria-hidden="true" size={16} />
          </DialogPrimitive.Close>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
