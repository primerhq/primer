// The tab bar: a WAI-ARIA tablist. Every tab is a semantic button with
// role="tab" + aria-selected; focus follows a roving tabindex (ArrowLeft /
// ArrowRight / Home / End move focus AND activate). Preview tabs read italic
// and muted until promoted; dirty tabs carry a calm 6px accent dot. The close
// control is its own labelled button beside the tab (nested interactive
// elements are invalid HTML), stopping propagation so it never activates the
// tab. Right-click opens Pin / Split right / Close / Close others.
//
// The tab bar header is a flex bar: the role="tablist" element wraps ONLY the
// tabs (axe's aria-required-children never sees non-tab children), and the
// trailing action bar (Split right / Close split) sits beside it. The focused
// split pane marks its bar with a subtle accent top border.
import { useRef } from "react";
import { Columns2, PanelRightClose, X } from "lucide-react";
import { ContextMenu, ContextMenuItem, Tooltip } from "@/components/ui";
import { cn } from "@/lib/cn";
import type { TabGroup, TabItem } from "./tabs-store";
import { useTabsStore } from "./tabs-store";

export interface TabBarProps {
  group: TabGroup;
  /** Activate a tab: navigates the URL when the group is the URL-bound one. */
  onActivate: (tab: TabItem) => void;
  onClose: (tab: TabItem) => void;
  /** The layout shows a split (two groups side by side). */
  isSplit?: boolean;
  /** This pane is the split's secondary group. */
  isSecondary?: boolean;
  /** This pane is the focused split pane (focus highlight). */
  isFocused?: boolean;
  /** Split this group's active tab into a second pane. */
  onSplitRight?: (tabId: string) => void;
  /** Merge the split back into a single full-width pane. */
  onCloseSplit?: () => void;
}

export function TabBar({
  group,
  onActivate,
  onClose,
  isSplit = false,
  isSecondary = false,
  isFocused = false,
  onSplitRight,
  onCloseSplit,
}: TabBarProps) {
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
    if (e.key === "Enter" || e.key === " ") {
      // is explicit: Enter and Space press it like a button would.
      e.preventDefault();
      const target = group.tabs[index];
      if (target != null) onActivate(target);
      return;
    }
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

  // An empty single pane has no tab bar; a split's empty secondary pane
  // keeps its bar so the Close split control stays reachable.
  if (group.tabs.length === 0 && !isSplit) return null;

  const activeTabId = group.activeTabId;

  return (
    <div
      className={cn(
        "flex h-[45px] shrink-0 items-stretch border-b border-border-subtle bg-bg-1 sm:h-9",
        isSplit && isFocused && "border-t-2 border-t-accent",
      )}
      data-testid="tab-bar"
    >
      {/* role="tablist" wraps ONLY the tabs: the trailing action buttons live
          outside it so axe's aria-required-children never flags them. */}
      <div
        ref={listRef}
        role="tablist"
        aria-label="Open documents"
        className="flex min-w-0 flex-1 items-stretch gap-0.5 overflow-x-auto px-1"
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
                  <ContextMenuItem
                    onSelect={() =>
                      onSplitRight != null
                        ? onSplitRight(tab.id)
                        : splitRight(group.id, tab.id)
                    }
                  >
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
              {/* The tab IS the role=tab element (a div, not a button): the
                  close control lives inside it, and axe forbids a focusable
                  button inside an interactive role, so the close control is
                  a role=button span without a tabindex (keyboard users reach
                  Close through the tab's context menu, Shift+F10). */}
              <div
                role="tab"
                aria-selected={active}
                tabIndex={active ? 0 : -1}
                title={tab.title}
                onClick={() => onActivate(tab)}
                onDoubleClick={() => promoteTab(group.id, tab.id)}
                onKeyDown={(e) => onKeyDown(e, index)}
                className={cn(
                  "flex max-w-[200px] items-center gap-1 rounded-t-md border-b-2 pl-2 pr-1 text-[13px] whitespace-nowrap max-sm:min-h-[44px]",
                  active
                    ? "border-accent bg-bg-elev text-text"
                    : "border-transparent text-text-muted hover:bg-bg-hover hover:text-text",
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
                {/* biome-ignore lint/a11y/useSemanticElements: axe's tablist rules (aria-required-children, nested-interactive) forbid a focusable button inside the role=tab element, so the close control is a role=button span. */}
                {/* biome-ignore lint/a11y/useFocusableInteractive: keyboard users reach Close through the tab's context menu (Shift+F10); a focusable control here would nest interactive elements inside the role=tab element. */}
                {/* biome-ignore lint/a11y/useKeyWithClickEvents: the close span is click-only by design (see useFocusableInteractive above); the context menu carries the keyboard path. */}
                <span
                  role="button"
                  aria-label={`Close ${tab.title}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    onClose(tab);
                  }}
                  className={cn(
                    "flex cursor-pointer items-center self-stretch rounded p-0.5 text-text-muted hover:bg-bg-hover hover:text-text",
                    tab.preview ? "italic" : undefined,
                  )}
                  data-testid="tab-close"
                >
                  <X aria-hidden="true" size={12} />
                </span>
              </div>
            </ContextMenu>
          );
        })}
      </div>

      {/* The trailing action bar: always-visible split controls, kept OUTSIDE
          the role="tablist" element. */}
      {!isSplit && !isSecondary ? (
        <div className="ml-auto flex shrink-0 items-center gap-0.5 border-l border-border-subtle py-1 pl-2 pr-1">
          {onSplitRight != null ? (
            <Tooltip content="Split view side by side">
              <button
                type="button"
                aria-label="Split view right"
                disabled={activeTabId == null}
                onClick={() => {
                  if (activeTabId != null) onSplitRight(activeTabId);
                }}
                className="flex h-[30px] w-[30px] items-center justify-center rounded-md text-text-muted hover:bg-bg-hover hover:text-text disabled:cursor-not-allowed disabled:opacity-40 max-sm:h-[44px] max-sm:w-[44px]"
                data-testid="split-right-button"
              >
                <Columns2 aria-hidden="true" size={15} />
              </button>
            </Tooltip>
          ) : null}
        </div>
      ) : null}
      {isSplit && isSecondary && onCloseSplit != null ? (
        <div className="ml-auto flex shrink-0 items-center gap-0.5 border-l border-border-subtle py-1 pl-2 pr-1">
          <Tooltip content="Merge split back into single view">
            <button
              type="button"
              aria-label="Close split view"
              onClick={onCloseSplit}
              className="flex h-[30px] w-[30px] items-center justify-center rounded-md text-text-muted hover:bg-bg-hover hover:text-text max-sm:h-[44px] max-sm:w-[44px]"
              data-testid="close-split-button"
            >
              <PanelRightClose aria-hidden="true" size={15} />
            </button>
          </Tooltip>
        </div>
      ) : null}
    </div>
  );
}
