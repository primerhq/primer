import * as ContextMenuPrimitive from "@radix-ui/react-context-menu";
import type { ReactNode } from "react";

export interface ContextMenuProps {
  children: ReactNode;
  menu: ReactNode;
}

// Right-click surface + portaled, collision-clamped menu.
export function ContextMenu({ children, menu }: ContextMenuProps) {
  return (
    <ContextMenuPrimitive.Root>
      <ContextMenuPrimitive.Trigger asChild>
        {children}
      </ContextMenuPrimitive.Trigger>
      <ContextMenuPrimitive.Portal container={document.body}>
        <ContextMenuPrimitive.Content className="primer-popover z-[var(--z-dropdown)] min-w-[180px] rounded-md border border-border-subtle bg-bg-elev p-1 shadow-[var(--shadow-elev)]">
          {menu}
        </ContextMenuPrimitive.Content>
      </ContextMenuPrimitive.Portal>
    </ContextMenuPrimitive.Root>
  );
}

export function ContextMenuItem({
  children,
  onSelect,
}: {
  children: ReactNode;
  onSelect?: () => void;
}) {
  return (
    <ContextMenuPrimitive.Item
      onSelect={onSelect}
      className="cursor-pointer rounded-sm px-3 py-2 text-[13px] text-text outline-none data-[highlighted]:bg-bg-hover"
    >
      {children}
    </ContextMenuPrimitive.Item>
  );
}
