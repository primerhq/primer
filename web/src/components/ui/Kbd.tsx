import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

// A keycap. 12px mono is the floor for meta text; keycaps sit on it.
export function Kbd({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <kbd
      className={cn(
        "inline-flex items-center rounded-[6px] border border-border-subtle bg-bg-2 px-1.5 py-0.5 font-mono text-xs text-text-muted",
        className,
      )}
    >
      {children}
    </kbd>
  );
}
