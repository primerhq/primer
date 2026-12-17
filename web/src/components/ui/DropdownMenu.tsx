import * as DropdownMenuPrimitive from "@radix-ui/react-dropdown-menu";
import type { ReactNode } from "react";

export interface DropdownMenuItemProps {
  children: ReactNode;
  onSelect?: () => void;
  danger?: boolean;
}

export function DropdownMenuItem({
  children,
  onSelect,
  danger,
}: DropdownMenuItemProps) {
  return (
    <DropdownMenuPrimitive.Item
      onSelect={onSelect}
      className={
        danger
          ? "cursor-pointer rounded-sm px-3 py-2 text-[13px] text-danger outline-none data-[highlighted]:bg-bg-hover"
          : "cursor-pointer rounded-sm px-3 py-2 text-[13px] text-text outline-none data-[highlighted]:bg-bg-hover"
      }
    >
      {children}
    </DropdownMenuPrimitive.Item>
  );
}

export interface DropdownMenuProps {
  trigger: ReactNode;
  children: ReactNode;
}

// Portaled + collision-clamped; full arrow-key / Escape keyboard nav is
// Radix's.
export function DropdownMenu({ trigger, children }: DropdownMenuProps) {
  return (
    <DropdownMenuPrimitive.Root>
      <DropdownMenuPrimitive.Trigger asChild>
        {trigger}
      </DropdownMenuPrimitive.Trigger>
      <DropdownMenuPrimitive.Portal container={document.body}>
        <DropdownMenuPrimitive.Content className="primer-popover z-[var(--z-dropdown)] min-w-[180px] rounded-md border border-border-subtle bg-bg-elev p-1 shadow-[var(--shadow-elev)]">
          {children}
        </DropdownMenuPrimitive.Content>
      </DropdownMenuPrimitive.Portal>
    </DropdownMenuPrimitive.Root>
  );
}
