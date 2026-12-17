import { type ReactNode, cloneElement, useId } from "react";
import { cn } from "@/lib/cn";

export interface FormFieldProps {
  id?: string;
  label: string;
  required?: boolean;
  help?: string;
  error?: string;
  children: ReactNode;
  className?: string;
}

// The SINGLE form field primitive across the app: one label, one help
// line, one inline error. The child control receives the id, the
// aria-describedby wiring and aria-invalid via cloneElement.
export function FormField({
  id,
  label,
  required,
  help,
  error,
  children,
  className,
}: FormFieldProps) {
  const autoId = useId();
  const fieldId = id ?? autoId;
  const helpId = `${fieldId}-help`;
  const errorId = `${fieldId}-error`;
  const describedBy =
    [help ? helpId : null, error ? errorId : null].filter(Boolean).join(" ") ||
    undefined;

  const control = cloneElement(
    children as React.ReactElement<Record<string, unknown>>,
    {
      id: fieldId,
      ...(describedBy ? { "aria-describedby": describedBy } : {}),
      ...(error ? { "aria-invalid": true } : {}),
    },
  );

  return (
    <div className={cn("flex flex-col gap-1.5", className)}>
      <label htmlFor={fieldId} className="text-[13px] font-medium text-text">
        {label}
        {required ? <span aria-hidden="true"> *</span> : null}
      </label>
      {control}
      {help ? (
        <p id={helpId} className="text-[12px] text-text-muted">
          {help}
        </p>
      ) : null}
      {error ? (
        <p id={errorId} role="alert" className="text-[12px] text-danger">
          {error}
        </p>
      ) : null}
    </div>
  );
}
