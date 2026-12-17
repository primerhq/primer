// The tab bar: a WAI-ARIA tablist. Every tab is a semantic button with
// role="tab" + aria-selected; focus follows a roving tabindex (ArrowLeft /
// ArrowRight / Home / End move focus AND activate). Preview tabs read italic
// and muted until promoted; dirty tabs carry a calm 6px accent dot. The close
// control is its own labelled button beside the tab (nested interactive
// elements are invalid HTML), stopping propagation so it never activates the
// tab. Right-click opens Pin / Split right / Close / Close others.
import { useRef } from "react";
import { X } from "lucide-react";
import { ContextMenu, ContextMenuItem } from "@/components/ui";
import { cn } from "@/lib/cn";
import type { TabGroup, TabItem } from "./tabs-store";
import { useTabsStore } from "./tabs-store";

export interface TabBarProps {
  group: TabGroup;
  /** Activate a tab: navigates the URL when the group is the URL-bound one. */
  onActivate: (tab: TabItem) => void;
  onClose: (tab: TabItem) => void;
}

export function TabBar({ group, onActivate, onClose }: TabBarProps) {
  const listRef = useRef<HTMLDivElement>(null);
  const promoteTab = useTabsStore((s) => s.promoteTab);
  const closeOtherTabs = useTabsStore((s) => s.closeOtherTabs);
  const splitRight = useTabsStore((s) => s.splitRight);

  const moveFocus = (toIndex: number): void => {
    const tabs = group.tabs;
    if (tabs.length === 0) return;
    const clamped =
      toIndex < 0 ? tabs.length - 1 : toIndex >= tabs.length ? 0 : toIndex;
    const target = tabs[clamped];
    if (target == null) return;
    onActivate(target);
    // Move DOM focus to the newly active tab button.
    const buttons =
      listRef.current?.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    buttons?.[clamped]?.focus();
  };

  const onKeyDown = (e: React.KeyboardEvent, index: number): void => {
    if (e.key === "ArrowRight") {
      e.preventDefault();
      moveFocus(index + 1);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      moveFocus(index - 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      moveFocus(0);
    } else if (e.key === "End") {
      e.preventDefault();
      moveFocus(group.tabs.length - 1);
    }
  };

  if (group.tabs.length === 0) return null;

  return (
    <div
      ref={listRef}
      role="tablist"
      aria-label="Open documents"
      className="flex h-9 shrink-0 items-stretch gap-0.5 overflow-x-auto border-b border-border-subtle bg-bg-1 px-1"
      data-testid="tab-bar"
    >
      {group.tabs.map((tab, index) => {
        const active = group.activeTabId === tab.id;
        return (
          <ContextMenu
            key={tab.id}
            menu={
              <>
                {tab.preview ? (
                  <ContextMenuItem
                    onSelect={() => promoteTab(group.id, tab.id)}
                  >
                    Pin (promote)
                  </ContextMenuItem>
                ) : null}
                <ContextMenuItem onSelect={() => splitRight(group.id, tab.id)}>
                  Split right
                </ContextMenuItem>
                <ContextMenuItem onSelect={() => onClose(tab)}>
                  Close
                </ContextMenuItem>
                <ContextMenuItem
                  onSelect={() => closeOtherTabs(group.id, tab.id)}
                >
                  Close others
                </ContextMenuItem>
              </>
            }
          >
            <div
              className={cn(
                "flex items-center gap-1 rounded-t-md border-b-2 pl-2",
                active
                  ? "border-accent bg-bg-elev"
                  : "border-transparent hover:bg-bg-hover",
              )}
            >
              <button
                type="button"
                role="tab"
                aria-selected={active}
                tabIndex={active ? 0 : -1}
                title={tab.title}
                onClick={() => onActivate(tab)}
                onDoubleClick={() => promoteTab(group.id, tab.id)}
                onKeyDown={(e) => onKeyDown(e, index)}
                className={cn(
                  "flex h-full max-w-[200px] items-center gap-1.5 pr-1 text-[13px] whitespace-nowrap",
                  active ? "text-text" : "text-text-muted hover:text-text",
                  tab.preview && "italic",
                )}
                data-testid="tab"
                data-active={active ? "true" : "false"}
              >
                <span className="min-w-0 truncate">{tab.title}</span>
                {tab.dirty ? (
                  <span
                    role="img"
                    aria-label="Unsaved changes"
                    className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent"
                    data-testid="dirty-dot"
                  />
                ) : null}
              </button>
              <button
                type="button"
                aria-label={`Close ${tab.title}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onClose(tab);
                }}
                className={cn(
                  "rounded p-0.5 text-text-muted hover:bg-bg-hover hover:text-text",
                  tab.preview ? "italic" : undefined,
                )}
                data-testid="tab-close"
              >
                <X aria-hidden="true" size={12} />
              </button>
            </div>
          </ContextMenu>
        );
      })}
    </div>
  );
}
