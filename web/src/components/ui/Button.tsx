import { Loader2 } from "lucide-react";
import { type ButtonHTMLAttributes, type Ref, forwardRef } from "react";
import { cn } from "@/lib/cn";

type Variant = "primary" | "secondary" | "ghost" | "danger";
type Size = "sm" | "md" | "icon";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  /** Work in flight: shows a spinner, blocks clicks, stays focusable. */
  busy?: boolean;
  /** Genuinely unavailable right now: same blocking, no spinner. */
  blocked?: boolean;
  ref?: Ref<HTMLButtonElement>;
}

const VARIANTS: Record<Variant, string> = {
  primary: "bg-accent text-accent-fg hover:bg-accent-hover",
  secondary: "bg-bg-2 text-text border border-border-control hover:bg-bg-hover",
  ghost: "bg-transparent text-text-secondary hover:bg-bg-hover hover:text-text",
  danger: "bg-danger text-bg hover:opacity-90",
};

const SIZES: Record<Size, string> = {
  sm: "h-8 px-3 text-[13px] max-sm:min-h-[44px] max-sm:min-w-[44px]",
  md: "h-9 px-4 text-[14px] max-sm:min-h-[44px] max-sm:min-w-[44px]",
  // 36px on pointer, 44px (tap minimum) below the 640px touch breakpoint.
  icon: "h-[44px] w-[44px] sm:h-9 sm:w-9",
};

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(
  function Button(
    {
      variant = "secondary",
      size = "md",
      busy,
      blocked,
      className,
      onClick,
      children,
      ...rest
    },
    ref,
  ) {
    const inactive = Boolean(busy || blocked);
    return (
      <button
        ref={ref}
        type="button"
        // Native `disabled` is reserved for genuinely unavailable actions;
        // busy/blocked stay FOCUSABLE so keyboard focus never drops.
        aria-disabled={inactive ? true : undefined}
        aria-busy={busy ? true : undefined}
        className={cn(
          "inline-flex items-center justify-center gap-2 rounded-md font-medium select-none",
          "transition-colors duration-150 ease-out",
          "disabled:pointer-events-none disabled:opacity-50",
          VARIANTS[variant],
          SIZES[size],
          inactive && "opacity-60",
          className,
        )}
        onClick={(e) => {
          if (inactive) {
            e.preventDefault();
            return;
          }
          onClick?.(e);
        }}
        {...rest}
      >
        {busy ? (
          <Loader2 aria-hidden="true" className="animate-spin" size={14} />
        ) : null}
        {children}
      </button>
    );
  },
);
