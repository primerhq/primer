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

  // cloneElement takes ONE element: when a field renders more than one
  // child (the model_list field adds a conditional block), children is
  // an array and cloneElement(array) yields a typeless element that
  // crashes React. Clone the first element child and render the rest.
  const childList = Array.isArray(children) ? children : [children];
  const [controlChild, ...restChildren] = childList;
  const control =
    controlChild != null
      ? cloneElement(
          controlChild as React.ReactElement<Record<string, unknown>>,
          {
            id: fieldId,
            ...(describedBy ? { "aria-describedby": describedBy } : {}),
            ...(error ? { "aria-invalid": true } : {}),
          },
        )
      : null;

  return (
    <div className={cn("flex flex-col gap-1.5", className)}>
      <label htmlFor={fieldId} className="text-[13px] font-medium text-text">
        {label}
        {required ? <span aria-hidden="true"> *</span> : null}
      </label>
      {control}
      {restChildren}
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
