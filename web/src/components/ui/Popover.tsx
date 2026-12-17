import * as PopoverPrimitive from "@radix-ui/react-popover";
import type { ReactNode } from "react";

export interface PopoverProps {
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  trigger: ReactNode;
  children: ReactNode;
  align?: "start" | "center" | "end";
}

// Portaled to document.body with viewport collision clamping (Radix defaults):
// never clipped by overflow:hidden panels, never cut off at the right edge.
export function Popover({
  open,
  onOpenChange,
  trigger,
  children,
  align = "start",
}: PopoverProps) {
  return (
    <PopoverPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <PopoverPrimitive.Trigger asChild>{trigger}</PopoverPrimitive.Trigger>
      <PopoverPrimitive.Portal container={document.body}>
        <PopoverPrimitive.Content
          align={align}
          sideOffset={6}
          className="primer-popover z-[var(--z-dropdown)] max-w-[min(92vw,360px)] rounded-md border border-border-subtle bg-bg-elev p-3 shadow-[var(--shadow-elev)]"
        >
          {children}
        </PopoverPrimitive.Content>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  );
}
