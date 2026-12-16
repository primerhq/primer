import { type LucideIcon, Inbox } from "lucide-react";
import type { ReactNode } from "react";

export interface EmptyStateProps {
  icon?: LucideIcon;
  heading: string;
  /** One sentence of guidance. */
  guidance: string;
  action?: ReactNode;
}

export function EmptyState({
  icon: Icon = Inbox,
  heading,
  guidance,
  action,
}: EmptyStateProps) {
  return (
    <div className="flex flex-col items-center justify-center gap-2 px-6 py-12 text-center">
      <Icon aria-hidden="true" size={28} className="text-text-muted" />
      <p className="text-[15px] font-medium text-text">{heading}</p>
      <p className="max-w-[52ch] text-[13px] text-text-secondary">{guidance}</p>
      {action ? <div className="mt-2">{action}</div> : null}
    </div>
  );
}
