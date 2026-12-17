import * as DialogPrimitive from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

export interface SheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: string;
  /** Drawer side on desktop. */
  side?: "right" | "left";
  /** Drawer width on desktop (px). Ignored on mobile. */
  width?: number;
  children?: ReactNode;
}

// Radix Dialog, responsive: a slide-over drawer on >= 640px, a true bottom
// sheet below it (rounded top, 85dvh cap, drag handle, scrim, Close,
// Escape, focus trap -- Radix provides the last three).
export function Sheet({
  open,
  onOpenChange,
  title,
  description,
  side = "right",
  width = 560,
  children,
}: SheetProps) {
  const desktopPosition =
    side === "right"
      ? "sm:left-auto sm:right-0 sm:translate-x-0 sm:top-0 sm:bottom-0 sm:translate-y-0"
      : "sm:left-0 sm:right-auto sm:top-0 sm:bottom-0 sm:translate-x-0 sm:translate-y-0";
  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal container={document.body}>
        <DialogPrimitive.Overlay
          className="primer-scrim fixed inset-0 bg-[var(--scrim)]"
          style={{ zIndex: "var(--z-modal)" }}
        />
        <DialogPrimitive.Content
          className={cn(
            // Mobile: bottom sheet.
            "fixed inset-x-0 bottom-0 max-h-[85dvh] overflow-y-auto rounded-t-xl",
            "border border-border-subtle bg-bg-elev p-5 shadow-[var(--shadow-elev)]",
            // Desktop: side drawer, width capped cleanly on small laptops.
            "sm:inset-x-auto sm:bottom-0 sm:top-0 sm:max-h-none sm:max-w-[92vw] sm:overflow-y-auto sm:rounded-none sm:border-y-0 sm:w-[var(--sheet-w)]",
            side === "left" ? "primer-sheet-left" : "primer-sheet-right",
            desktopPosition,
          )}
          style={
            {
              "--sheet-w": `${width}px`,
              zIndex: "var(--z-modal)",
            } as React.CSSProperties
          }
        >
          <div
            aria-hidden="true"
            className="mx-auto mb-3 h-1 w-10 rounded-full bg-border-control sm:hidden"
          />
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
            className="absolute right-2 top-2 flex h-[44px] w-[44px] items-center justify-center rounded-md text-text-muted hover:bg-bg-hover hover:text-text"
          >
            <X aria-hidden="true" size={16} />
          </DialogPrimitive.Close>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
