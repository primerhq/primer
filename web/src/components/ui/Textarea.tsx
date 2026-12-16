import {
  type Ref,
  type TextareaHTMLAttributes,
  forwardRef,
  useLayoutEffect,
  useRef,
} from "react";
import { cn } from "@/lib/cn";

export interface TextareaProps
  extends TextareaHTMLAttributes<HTMLTextAreaElement> {
  invalid?: boolean;
  /** Grow with content instead of scrolling. */
  autoSize?: boolean;
  ref?: Ref<HTMLTextAreaElement>;
}

export const Textarea = forwardRef<HTMLTextAreaElement, TextareaProps>(
  function Textarea({ className, invalid, autoSize, ...rest }, ref) {
    const innerRef = useRef<HTMLTextAreaElement | null>(null);
    useLayoutEffect(() => {
      const el = innerRef.current;
      if (!el || !autoSize) return;
      el.style.height = "auto";
      el.style.height = `${el.scrollHeight}px`;
    });
    return (
      <textarea
        ref={(node) => {
          innerRef.current = node;
          if (typeof ref === "function") ref(node);
          else if (ref) ref.current = node;
        }}
        aria-invalid={invalid ? true : undefined}
        className={cn(
          "w-full rounded-md border bg-bg-1 px-3 py-2 text-text placeholder:text-text-muted",
          "transition-colors duration-150 ease-out",
          invalid ? "border-danger" : "border-border-control",
          className,
        )}
        {...rest}
      />
    );
  },
);
