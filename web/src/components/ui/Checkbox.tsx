import * as CheckboxPrimitive from "@radix-ui/react-checkbox";
import { Check, Minus } from "lucide-react";
import { cn } from "@/lib/cn";

export interface CheckboxProps {
  checked?: boolean | "indeterminate";
  onCheckedChange?: (checked: boolean) => void;
  disabled?: boolean;
  id?: string;
  "aria-label"?: string;
  "aria-describedby"?: string;
  className?: string;
}

// Radix Checkbox: the native checkbox semantics (space toggles, label
// wiring through FormField's cloneElement), a visible focus ring, and an
// explicit disabled state. Below the 640px touch breakpoint the Root grows
// to a 44px tap area (the visual box stays 18px inside it), so phone users
// never chase an 18px target.
export function Checkbox({ className, checked, ...rest }: CheckboxProps) {
  return (
    <CheckboxPrimitive.Root
      className={cn(
        "group flex shrink-0 items-center justify-center rounded-md",
        "max-sm:h-[44px] max-sm:w-[44px] sm:h-[18px] sm:w-[18px]",
        "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
        "disabled:cursor-not-allowed disabled:opacity-50",
        className,
      )}
      {...rest}
      checked={checked}
    >
      <span
        className={cn(
          "flex h-[18px] w-[18px] items-center justify-center rounded-[5px]",
          "border border-border-control bg-bg-1 text-accent-fg",
          "transition-colors duration-150 ease-[var(--ease-pop)]",
          "group-data-[state=checked]:border-accent group-data-[state=checked]:bg-accent",
          "group-data-[state=indeterminate]:border-accent group-data-[state=indeterminate]:bg-accent",
        )}
      >
        <CheckboxPrimitive.Indicator>
          {checked === "indeterminate" ? (
            <Minus aria-hidden="true" size={13} strokeWidth={3} />
          ) : (
            <Check aria-hidden="true" size={13} strokeWidth={3} />
          )}
        </CheckboxPrimitive.Indicator>
      </span>
    </CheckboxPrimitive.Root>
  );
}
