import { useState } from "react";
import { NavLink } from "react-router-dom";
import type { LucideIcon } from "lucide-react";
import { Button, Sheet } from "@/components/ui";
import { cn } from "@/lib/cn";

export interface SectionSwitcherProps {
  /** The sheet + nav landmark name ("Platform", "System"). */
  ariaLabel: string;
  /** The sheet title shown above the grouped links. */
  groups: Array<{
    title: string;
    items: Array<{ slug: string; label: string; icon?: LucideIcon }>;
  }>;
  /** The currently active section slug ("" when nothing matches). */
  activeSlug: string;
  /** The route base, e.g. "/platform" or "/system". */
  basePath: string;
}

// The mobile section switcher: a compact bar naming the current section
// plus a "Sections" button opening a Sheet with every grouped link. Each
// pick navigates and closes the sheet. Hidden at >= 768px, where the
// permanent sidebar takes over.
export function SectionSwitcher({
  ariaLabel,
  groups,
  activeSlug,
  basePath,
}: SectionSwitcherProps) {
  const [open, setOpen] = useState(false);
  const current = groups
    .flatMap((g) => g.items)
    .find((item) => item.slug === activeSlug);

  return (
    <>
      <div className="flex shrink-0 items-center gap-2 border-b border-border-subtle bg-bg-1 px-2 py-1.5 md:hidden">
        <span className="min-w-0 flex-1 truncate text-[14px] font-medium text-text">
          {current?.label ?? ariaLabel}
        </span>
        <Button
          variant="secondary"
          size="sm"
          aria-haspopup="dialog"
          onClick={() => setOpen(true)}
        >
          Sections
        </Button>
      </div>
      <Sheet open={open} onOpenChange={setOpen} title={`${ariaLabel} sections`}>
        <nav aria-label={ariaLabel} className="flex flex-col">
          {groups.map((group) => (
            <div key={group.title} className="mb-2">
              <p className="px-3 pb-1 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
                {group.title}
              </p>
              {group.items.map((item) => (
                <NavLink
                  key={item.slug}
                  to={`${basePath}/${item.slug}`}
                  onClick={() => setOpen(false)}
                  className={({ isActive }) =>
                    cn(
                      "flex min-h-[44px] items-center gap-2 rounded-md px-3 text-[14px] text-text-secondary transition-colors duration-150 hover:bg-bg-hover hover:text-text",
                      isActive && "bg-accent-dim text-accent",
                    )
                  }
                >
                  {item.icon != null ? (
                    <item.icon
                      aria-hidden="true"
                      size={15}
                      className="shrink-0"
                    />
                  ) : null}
                  {item.label}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
      </Sheet>
    </>
  );
}
