import * as SelectPrimitive from "@radix-ui/react-select";
import * as TooltipPrimitive from "@radix-ui/react-tooltip";
import { Check, ChevronDown } from "lucide-react";
import { cn } from "@/lib/cn";

export interface SelectOption {
  value: string;
  label: string;
  description?: string;
  /** A choice that is shown but cannot be picked. */
  disabled?: boolean;
  /** A visible second line, such as why the choice is disabled. */
  hint?: string;
  /** Options with the same group are listed together under this heading. */
  group?: string;
}

export interface SelectProps {
  value?: string;
  onValueChange?: (value: string) => void;
  options: SelectOption[];
  placeholder?: string;
  disabled?: boolean;
  id?: string;
  "aria-label"?: string;
  className?: string;
}

// Portaled + collision-clamped; arrow keys / Escape / typeahead are Radix's.
export function Select({
  value,
  onValueChange,
  options,
  placeholder,
  disabled,
  className,
  ...rest
}: SelectProps) {
  const hasDescriptions = options.some((o) => Boolean(o.description?.trim()));
  const optionItems = options.map((opt) => {
    const item = (
      <SelectPrimitive.Item
        key={opt.value}
        value={opt.value}
        disabled={opt.disabled}
        className="relative flex cursor-pointer select-none flex-col items-start rounded-sm py-2 pl-8 pr-3 text-[13px] text-text outline-none data-[disabled]:cursor-default data-[highlighted]:bg-bg-hover data-[disabled]:text-text-muted"
      >
        <SelectPrimitive.ItemIndicator className="absolute left-2">
          <Check aria-hidden="true" size={13} />
        </SelectPrimitive.ItemIndicator>
        <SelectPrimitive.ItemText>{opt.label}</SelectPrimitive.ItemText>
        {opt.hint ? (
          <span className="max-w-[280px] text-[12px] text-text-muted">
            {opt.hint}
          </span>
        ) : null}
      </SelectPrimitive.Item>
    );
    if (!opt.description?.trim()) return item;
    return (
      <TooltipPrimitive.Root key={opt.value}>
        <TooltipPrimitive.Trigger asChild>{item}</TooltipPrimitive.Trigger>
        <TooltipPrimitive.Portal container={document.body}>
          <TooltipPrimitive.Content
            side="right"
            align="center"
            sideOffset={8}
            collisionPadding={12}
            className="primer-popover pointer-events-none z-[calc(var(--z-dropdown)+10)] max-w-[300px] rounded-md border border-border-subtle bg-bg-elev px-3 py-2 text-[12px] leading-relaxed text-text-secondary shadow-[var(--shadow-elev)]"
          >
            {opt.description}
            <TooltipPrimitive.Arrow className="fill-bg-elev" />
          </TooltipPrimitive.Content>
        </TooltipPrimitive.Portal>
      </TooltipPrimitive.Root>
    );
  });
  const list = [...new Set(options.map((o) => o.group))].map((group) => {
    const items = optionItems.filter((_, i) => options[i]?.group === group);
    if (!group) return items;
    return (
      <SelectPrimitive.Group
        key={group}
        className="not-first:mt-1 not-first:border-t not-first:border-border-subtle not-first:pt-1"
      >
        <SelectPrimitive.Label className="px-3 pb-1 pt-2 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
          {group}
        </SelectPrimitive.Label>
        {items}
      </SelectPrimitive.Group>
    );
  });

  return (
    <SelectPrimitive.Root
      value={value}
      onValueChange={onValueChange}
      disabled={disabled}
    >
      <SelectPrimitive.Trigger
        id={rest.id}
        aria-label={rest["aria-label"]}
        className={cn(
          "flex h-9 w-full items-center justify-between gap-2 rounded-md border border-border-control bg-bg-1 px-3 text-[14px] text-text",
          "transition-colors duration-150 ease-out data-[state=open]:border-accent",
          className,
        )}
      >
        <SelectPrimitive.Value placeholder={placeholder ?? "Select..."} />
        <SelectPrimitive.Icon asChild>
          <ChevronDown aria-hidden="true" size={14} />
        </SelectPrimitive.Icon>
      </SelectPrimitive.Trigger>
      <SelectPrimitive.Portal container={document.body}>
        <SelectPrimitive.Content
          position="popper"
          sideOffset={6}
          className="primer-popover z-[var(--z-dropdown)] max-h-[min(340px,var(--radix-select-content-available-height))] min-w-[var(--radix-select-trigger-width)] overflow-y-auto rounded-md border border-border-subtle bg-bg-elev p-1 shadow-[var(--shadow-elev)]"
        >
          <SelectPrimitive.Viewport>
            {hasDescriptions ? (
              <TooltipPrimitive.Provider
                delayDuration={150}
                skipDelayDuration={0}
              >
                {list}
              </TooltipPrimitive.Provider>
            ) : (
              list
            )}
          </SelectPrimitive.Viewport>
        </SelectPrimitive.Content>
      </SelectPrimitive.Portal>
    </SelectPrimitive.Root>
  );
}
