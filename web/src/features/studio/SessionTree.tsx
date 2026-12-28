import { type KeyboardEvent, type ReactNode, useRef, useState } from "react";
import { ChevronRight } from "lucide-react";
import type { SessionTreeRow } from "@/api/types";
import { ContextMenu } from "@/components/ui";
import { cn } from "@/lib/cn";
import { relativeTime } from "@/lib/time";
import { usePreferences } from "@/stores/preferences";
import {
  countsText,
  olderText,
  type TreeLine,
  visibleRows,
} from "./session-tree";

// Deeper rows indent no further, so that names stay readable.
const INDENT_LEVELS = 6;

type SessionLine = Extract<TreeLine, { kind: "session" }>;

export function SessionTree({
  items,
  more,
  currentId = null,
  homeWorkspaceId,
  label,
  onOpen,
  menu,
}: {
  items: readonly SessionTreeRow[];
  more?: Readonly<Record<string, number>>;
  currentId?: string | null;
  /** A row in another workspace says which. */
  homeWorkspaceId: string;
  label: string;
  onOpen: (row: SessionTreeRow) => void;
  menu?: (row: SessionTreeRow) => ReactNode;
}) {
  const opened = usePreferences((s) => s.openedSessionIds);
  const setOpened = usePreferences((s) => s.setSessionOpened);
  const [focusId, setFocusId] = useState<string | null>(null);
  const elements = useRef(new Map<string, HTMLDivElement>());
  const lines = visibleRows(items, opened, currentId, more);
  const rows = lines.filter((l): l is SessionLine => l.kind === "session");
  // One tab stop: where the focus was, else the open session, else the top.
  const tabStop =
    [focusId, currentId].find((id) => rows.some((r) => r.id === id)) ??
    rows[0]?.id;

  const focus = (id: string | null | undefined) => {
    if (id) elements.current.get(id)?.focus();
  };

  // The arrow keys of the ARIA tree pattern.
  const onKeyDown = (event: KeyboardEvent, line: SessionLine) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    const at = rows.findIndex((r) => r.id === line.id);
    const actions: Record<string, () => void> = {
      ArrowDown: () => focus(rows[at + 1]?.id),
      ArrowUp: () => focus(rows[at - 1]?.id),
      Home: () => focus(rows[0]?.id),
      End: () => focus(rows[rows.length - 1]?.id),
      ArrowRight: () => {
        const next = rows[at + 1];
        if (line.hasChildren && !line.open) setOpened(line.id, true);
        else if (next?.parentId === line.id) focus(next.id);
      },
      ArrowLeft: () => {
        if (line.open && !line.pinned) setOpened(line.id, false);
        else focus(line.parentId);
      },
      Enter: () => onOpen(line.row),
      " ": () => onOpen(line.row),
    };
    const action = actions[event.key];
    if (!action) return;
    event.preventDefault();
    action();
  };

  return (
    <div role="tree" aria-label={label} className="flex flex-col">
      {lines.map((line) => {
        if (line.kind === "more") {
          return (
            <div key={line.id} role="none" className="flex items-stretch">
              <Indent level={line.level} />
              <span className="py-1 pl-5 pr-2 text-[12px] text-text-muted max-sm:pl-11">
                {olderText(line.count)}
              </span>
            </div>
          );
        }
        const { row } = line;
        const selected = line.id === currentId;
        const detail = [
          row.below.total > 0 ? countsText(row.below) : "",
          row.workspace_id === homeWorkspaceId ? "" : row.workspace_name,
          row.parent_name ? `Started by ${row.parent_name}` : "",
        ]
          .filter(Boolean)
          .join(" · ");
        const item = (
          <div
            key={line.id}
            role="treeitem"
            aria-level={line.level}
            aria-setsize={line.setsize}
            aria-posinset={line.posinset}
            aria-expanded={line.hasChildren ? line.open : undefined}
            aria-selected={selected}
            tabIndex={line.id === tabStop ? 0 : -1}
            ref={(element) => {
              if (element) elements.current.set(line.id, element);
              else elements.current.delete(line.id);
            }}
            onFocus={() => setFocusId(line.id)}
            onClick={() => onOpen(row)}
            onKeyDown={(event) => onKeyDown(event, line)}
            className={cn(
              "flex cursor-pointer items-stretch rounded-md hover:bg-bg-hover max-sm:min-h-[44px]",
              selected && "bg-bg-hover",
            )}
          >
            <Indent level={line.level} />
            {line.hasChildren ? (
              // A pointer shortcut for the arrow keys on the row.
              <span
                aria-hidden="true"
                data-testid="tree-toggle"
                onClick={(event) => {
                  event.stopPropagation();
                  if (!line.pinned) setOpened(line.id, !line.open);
                }}
                className="flex w-5 shrink-0 items-center justify-center text-text-muted max-sm:w-11"
              >
                <ChevronRight
                  size={13}
                  className={cn(
                    "transition-transform duration-150",
                    line.open && "rotate-90",
                    line.pinned && "opacity-40",
                  )}
                />
              </span>
            ) : (
              <span aria-hidden="true" className="w-5 shrink-0 max-sm:w-11" />
            )}
            <span className="flex min-w-0 flex-1 flex-col justify-center py-1.5 pr-2">
              <span className="flex items-center gap-2">
                <StateDot row={row} />
                <span
                  className={cn(
                    "min-w-0 flex-1 truncate text-[13px]",
                    selected ? "text-text" : "text-text-secondary",
                  )}
                >
                  {row.name ?? row.session_id}
                </span>
                <span className="shrink-0 text-[12px] tabular-nums text-text-muted">
                  {relativeTime(row.last_activity_at)}
                </span>
              </span>
              {detail ? (
                <span className="truncate pl-4 text-[12px] text-text-muted">
                  {detail}
                </span>
              ) : null}
            </span>
          </div>
        );
        return menu ? (
          <ContextMenu key={line.id} menu={menu(row)}>
            {item}
          </ContextMenu>
        ) : (
          item
        );
      })}
    </div>
  );
}

// One thin line per level, so it stays clear who belongs to whom.
function Indent({ level }: { level: number }) {
  const depth = Math.min(level, INDENT_LEVELS) - 1;
  return Array.from({ length: depth }, (_, i) => i + 1).map((step) => (
    <span
      key={step}
      aria-hidden="true"
      className="w-3 shrink-0 border-r border-border-subtle"
    />
  ));
}

// An idle session is normal: only one that waits for a person asks for one.
function StateDot({ row }: { row: SessionTreeRow }) {
  const [label, tone] = row.needs_person
    ? ["Needs attention", "bg-attention"]
    : row.session_state === "running"
      ? ["Running", "bg-success"]
      : row.status === "paused"
        ? ["Paused", "bg-info"]
        : row.session_state !== "ended"
          ? ["Idle", "bg-text-muted/60"]
          : row.ended_reason === "failed"
            ? ["Failed", "bg-danger"]
            : ["Ended", "bg-text-muted/60"];
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      className={cn("h-2 w-2 shrink-0 rounded-full", tone)}
    />
  );
}
