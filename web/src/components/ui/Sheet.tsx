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
  /** Optional sticky action bar at the bottom (Cancel / Save and the like). */
  footer?: ReactNode;
}

// Radix Dialog, responsive: a slide-over drawer on >= 640px, a true bottom
// sheet below it (rounded top, 85dvh cap, drag handle, scrim, Close,
// Escape, focus trap -- Radix provides the last three). Three zones: a
// sticky header, a scrollable body, and an optional sticky footer.
export function Sheet({
  open,
  onOpenChange,
  title,
  description,
  side = "right",
  width = 560,
  children,
  footer,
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
            // Mobile: bottom sheet, a flex column so header and footer stay
            // put while only the body scrolls.
            "fixed inset-x-0 bottom-0 flex max-h-[85dvh] flex-col overflow-hidden rounded-t-xl",
            "border border-border-subtle bg-bg-elev shadow-[var(--shadow-elev)]",
            // Desktop: side drawer, width capped cleanly on small laptops.
            "sm:inset-x-auto sm:bottom-0 sm:top-0 sm:max-h-none sm:max-w-[92vw] sm:rounded-none sm:border-y-0 sm:w-[var(--sheet-w)]",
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
          <div className="relative shrink-0 border-b border-border-subtle px-6 py-4 pr-12">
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
            <DialogPrimitive.Close
              aria-label="Close"
              className="absolute right-3 top-3 flex h-[44px] w-[44px] items-center justify-center rounded-md text-text-muted hover:bg-bg-hover hover:text-text"
            >
              <X aria-hidden="true" size={16} />
            </DialogPrimitive.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5">
            {children}
          </div>
          {footer != null ? (
            <div className="shrink-0 border-t border-border-subtle bg-bg-1/90 px-6 py-3.5">
              {footer}
            </div>
          ) : null}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
