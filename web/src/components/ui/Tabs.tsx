import * as TabsPrimitive from "@radix-ui/react-tabs";
import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

export interface TabsProps {
  value: string;
  onValueChange: (value: string) => void;
  children: ReactNode;
  className?: string;
}

// Full role="tablist"/tab/tabpanel semantics, roving tabindex and arrow-key
// navigation come from Radix; this adds the active indicator styling.
// Compose: <Tabs value onValueChange><TabsList>...</TabsList><TabPanel/>...</Tabs>
export function Tabs({ value, onValueChange, children, className }: TabsProps) {
  return (
    <TabsPrimitive.Root
      value={value}
      onValueChange={onValueChange}
      className={cn("flex flex-col gap-3", className)}
    >
      {children}
    </TabsPrimitive.Root>
  );
}

export function TabsList({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <TabsPrimitive.List
      className={cn("flex gap-1 border-b border-border-subtle", className)}
    >
      {children}
    </TabsPrimitive.List>
  );
}

export function Tab({
  value,
  children,
}: {
  value: string;
  children: ReactNode;
}) {
  return (
    <TabsPrimitive.Trigger
      value={value}
      className={cn(
        "-mb-px border-b-2 border-transparent px-3 py-2 text-[13px] text-text-secondary max-sm:min-h-[44px]",
        "transition-colors duration-150 ease-out hover:text-text",
        "data-[state=active]:border-accent data-[state=active]:text-text",
      )}
    >
      {children}
    </TabsPrimitive.Trigger>
  );
}

export function TabPanel({
  value,
  children,
  className,
}: {
  value: string;
  children: ReactNode;
  className?: string;
}) {
  return (
    <TabsPrimitive.Content
      value={value}
      className={cn(
        "primer-panel-enter text-[14px] text-text outline-none",
        className,
      )}
    >
      {children}
    </TabsPrimitive.Content>
  );
}
