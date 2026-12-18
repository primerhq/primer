import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

export interface FormSectionProps {
  title: string;
  description?: string;
  /** 1: a single column; 2: two columns from the sm breakpoint up. */
  columns?: 1 | 2;
  children: ReactNode;
  className?: string;
}

// A grouped card section for forms: a titled, optionally described fieldset
// that keeps related fields together and readable on wide screens.
export function FormSection({
  title,
  description,
  columns = 1,
  children,
  className,
}: FormSectionProps) {
  return (
    <fieldset
      className={cn(
        "rounded-lg border border-border-subtle bg-bg-1/50 p-4",
        className,
      )}
    >
      <legend className="px-1 text-[13px] font-semibold text-text">
        {title}
      </legend>
      {description != null ? (
        <p className="mt-1 text-[12px] text-text-muted">{description}</p>
      ) : null}
      <div
        className={
          columns === 2
            ? "mt-3 grid grid-cols-1 gap-3.5 sm:grid-cols-2"
            : "mt-3 flex flex-col gap-3.5"
        }
      >
        {children}
      </div>
    </fieldset>
  );
}
