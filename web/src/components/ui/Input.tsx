import { type InputHTMLAttributes, type Ref, forwardRef } from "react";
import { cn } from "@/lib/cn";

export interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  invalid?: boolean;
  ref?: Ref<HTMLInputElement>;
}

export const Input = forwardRef<HTMLInputElement, InputProps>(function Input(
  { className, invalid, ...rest },
  ref,
) {
  return (
    <input
      ref={ref}
      aria-invalid={invalid ? true : undefined}
      className={cn(
        "h-9 w-full rounded-md border bg-bg-1 px-3 text-text placeholder:text-text-muted",
        "transition-colors duration-150 ease-out",
        invalid ? "border-danger" : "border-border-control",
        className,
      )}
      {...rest}
    />
  );
});
