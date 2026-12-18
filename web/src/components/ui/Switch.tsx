import * as SwitchPrimitive from "@radix-ui/react-switch";
import { cn } from "@/lib/cn";

export interface SwitchProps {
  checked?: boolean;
  onCheckedChange?: (checked: boolean) => void;
  disabled?: boolean;
  id?: string;
  "aria-label"?: string;
  "aria-describedby"?: string;
  className?: string;
}

// Radix Switch: an accessible on/off toggle. The thumb moves with an
// explicit transform transition (never transition: all). Below the 640px
// touch breakpoint the Root grows to a 44px tap area (the visual track
// stays inside it), so phone users never chase a 22px target.
export function Switch({ className, ...rest }: SwitchProps) {
  return (
    <SwitchPrimitive.Root
      className={cn(
        "group inline-flex shrink-0 cursor-pointer items-center justify-center rounded-md",
        "max-sm:h-[44px] max-sm:w-[44px] sm:h-[22px] sm:w-[38px]",
        "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
        "disabled:cursor-not-allowed disabled:opacity-50",
        className,
      )}
      {...rest}
    >
      <span
        className={cn(
          "relative flex h-[22px] w-[38px] items-center rounded-full",
          "border border-border-control bg-bg-2",
          "transition-colors duration-150 ease-[var(--ease-pop)]",
          "group-data-[state=checked]:border-accent group-data-[state=checked]:bg-accent",
        )}
      >
        <SwitchPrimitive.Thumb
          className={cn(
            "pointer-events-none block h-[16px] w-[16px] rounded-full bg-bg-elev shadow-[var(--shadow-sm)]",
            "transition-transform duration-150 ease-[var(--ease-pop)]",
            "data-[state=checked]:translate-x-[18px] data-[state=unchecked]:translate-x-[2px]",
          )}
        />
      </span>
    </SwitchPrimitive.Root>
  );
}
