import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Badge,
  Banner,
  Button,
  Checkbox,
  EmptyState,
  Skeleton,
} from "@/components/ui";
import {
  ChevronLeft,
  ChevronRight,
  Plus,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { ConfirmDialog } from "./ConfirmDialog";
import { cn } from "@/lib/cn";

export interface ColumnDef<T> {
  key: string;
  header: string;
  /** Fixed width (any CSS length). Omit to let the column share the row's
      remaining space. */
  width?: string;
  align?: "left" | "right";
  hideOnMobile?: boolean;
  render: (item: T) => ReactNode;
}

export interface EntityListPageProps<T> {
  title: string;
  /** Plural noun for the count badge and list label, e.g. "providers". */
  noun: string;
  /** Singular noun for "New X" and "Delete X?" copy, e.g. "provider". */
  singular: string;
  /** Total matching entities from the server, or null when unknown. */
  total: number | null;
  items: T[];
  getId: (item: T) => string;
  loading: boolean;
  error: unknown | null;
  onRetry: () => void;
  /** Called with the debounced (200ms) search term; omit to hide search. */
  onSearch?: (query: string) => void;
  searchPlaceholder?: string;
  /** Optional filter/tab slot rendered in the header. */
  filters?: ReactNode;
  /** Hide the header's title, count badge and "New" button (when the page
      renders its own always-visible header). Search and filters still show. */
  hideTitle?: boolean;
  /** Optional content rendered between the header and the list. */
  topSlot?: ReactNode;
  /** Primary "+ New ..." action; omit to hide. */
  onNew?: () => void;
  newLabel?: string;
  /** Single-cell row rendering; used when `columns` is not provided. */
  renderRow?: (item: T) => ReactNode;
  /** Structured columns; when provided they replace renderRow's single cell
      and give the table a column header bar. */
  columns?: ColumnDef<T>[];
  /** Optional per-row trailing actions (menu), rendered before the checkbox. */
  rowActions?: (item: T) => ReactNode;
  /** Optional row click (e.g. open the edit form). Checkbox and rowActions
      clicks stop propagation so they never trigger it. */
  onRowClick?: (item: T) => void;
  /** Whether a row may be selected for bulk delete; defaults to all. */
  isSelectable?: (item: T) => boolean;
  /** Bulk delete; may throw to show an inline refusal in the confirm dialog. */
  onDeleteSelected?: (ids: string[]) => Promise<void>;
  offset: number;
  limit: number;
  onPageChange: (offset: number) => void;
  emptyHeading: string;
  emptyGuidance: string;
  emptyAction?: ReactNode;
}

// The ONE operate-grade list container across the platform: header with
// count + debounced search + filters + primary action, an elevated table
// surface with a column header bar, per-row selection with a bulk-delete
// bar, server-offset pagination in an integrated footer bar, and skeleton /
// error / empty states. Pages supply data and row rendering; this owns
// selection, pagination chrome, and the loading/error/empty presentation.
export function EntityListPage<T>({
  title,
  noun,
  singular,
  total,
  items,
  getId,
  loading,
  error,
  onRetry,
  onSearch,
  searchPlaceholder,
  filters,
  hideTitle,
  topSlot,
  onNew,
  newLabel,
  renderRow,
  columns,
  rowActions,
  onRowClick,
  isSelectable,
  onDeleteSelected,
  offset,
  limit,
  onPageChange,
  emptyHeading,
  emptyGuidance,
  emptyAction,
}: EntityListPageProps<T>) {
  const [searchText, setSearchText] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkError, setBulkError] = useState<unknown>(null);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const selectable = useMemo(
    () => items.filter((item) => (isSelectable ? isSelectable(item) : true)),
    [items, isSelectable],
  );
  const allSelected =
    selectable.length > 0 &&
    selectable.every((item) => selected.has(getId(item)));
  const someSelected = selected.size > 0 && !allSelected;

  // Debounce search: fire onSearch 200ms after the last keystroke.
  useEffect(() => {
    if (!onSearch) return;
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => onSearch(searchText), 200);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [searchText, onSearch]);

  // Drop selection for rows that are no longer present (page change, delete).
  useEffect(() => {
    setSelected((prev) => {
      if (prev.size === 0) return prev;
      const present = new Set(items.map(getId));
      const next = new Set([...prev].filter((id) => present.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [items, getId]);

  const toggle = (id: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleAll = () => {
    setSelected(allSelected ? new Set() : new Set(selectable.map(getId)));
  };

  const confirmBulkDelete = async () => {
    if (!onDeleteSelected) return;
    setBulkBusy(true);
    setBulkError(null);
    try {
      await onDeleteSelected([...selected]);
      setSelected(new Set());
      setConfirmOpen(false);
    } catch (err) {
      setBulkError(err);
    } finally {
      setBulkBusy(false);
    }
  };

  const rangeStart = items.length === 0 ? 0 : offset + 1;
  const rangeEnd = offset + items.length;
  const canPrev = offset > 0;
  const canNext =
    total != null ? offset + limit < total : items.length === limit;

  const columnCellClass = (col: ColumnDef<T>) =>
    cn(
      "min-w-0",
      col.width == null && "flex-1",
      col.align === "right" && "text-right",
      col.hideOnMobile && "max-sm:hidden",
    );
  const columnStyle = (col: ColumnDef<T>) =>
    col.width != null ? { width: col.width } : undefined;

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      {hideTitle && !onSearch && filters == null ? null : (
        <header className="flex flex-wrap items-center gap-3">
          {hideTitle ? null : (
            <>
              <h1 className="text-[18px] font-semibold text-text">{title}</h1>
              {total != null ? (
                <Badge tone="neutral">
                  <span className="tabular-nums">{total}</span>{" "}
                  {total === 1 ? singular : noun}
                </Badge>
              ) : null}
            </>
          )}
          <div className="ml-auto flex flex-wrap items-center gap-2">
            {onSearch ? (
              <div className="relative">
                <Search
                  aria-hidden="true"
                  size={14}
                  className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-text-muted"
                />
                <input
                  type="search"
                  aria-label={`Search ${noun}`}
                  placeholder={searchPlaceholder ?? `Search ${noun}...`}
                  value={searchText}
                  onChange={(e) => setSearchText(e.target.value)}
                  className="h-9 w-56 rounded-md border border-border-control bg-bg-1 pl-8 pr-8 text-[14px] text-text placeholder:text-text-muted"
                />
                {searchText.length > 0 ? (
                  <button
                    type="button"
                    aria-label="Clear search"
                    className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-0.5 text-text-muted hover:bg-bg-hover hover:text-text"
                    onClick={() => setSearchText("")}
                  >
                    <X aria-hidden="true" size={14} />
                  </button>
                ) : null}
              </div>
            ) : null}
            {filters}
            {hideTitle ? null : onNew ? (
              <Button variant="primary" onClick={onNew}>
                <Plus aria-hidden="true" size={15} />
                {newLabel ?? `New ${singular}`}
              </Button>
            ) : null}
          </div>
        </header>
      )}

      {topSlot}

      {error != null && items.length === 0 ? (
        <Banner tone="danger" title={`Couldn't load ${noun}`} onRetry={onRetry}>
          {error instanceof Error ? error.message : String(error)}
        </Banner>
      ) : null}

      {loading && items.length === 0 ? (
        <div className="flex flex-col gap-2" data-testid="entity-list-loading">
          {Array.from({ length: 5 }).map((_, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: fixed set of placeholder rows
            <Skeleton key={`sk-${i}`} className="h-14 w-full" />
          ))}
        </div>
      ) : null}

      {!loading && !error && items.length === 0 ? (
        <EmptyState
          heading={emptyHeading}
          guidance={emptyGuidance}
          action={
            emptyAction ??
            (onNew ? (
              <Button variant="primary" onClick={onNew}>
                {newLabel ?? `New ${singular}`}
              </Button>
            ) : undefined)
          }
        />
      ) : null}

      {items.length > 0 ? (
        <div className="overflow-hidden rounded-xl border border-border-subtle bg-bg-1/75 shadow-[inset_0_1px_0_oklch(1_0_0/0.06),var(--shadow-sm)]">
          <div className="flex items-center gap-3 border-b border-border-subtle bg-bg-2/70 px-4 py-2.5">
            {selectable.length > 0 ? (
              <span role="none" className="shrink-0">
                <Checkbox
                  checked={
                    allSelected ? true : someSelected ? "indeterminate" : false
                  }
                  onCheckedChange={toggleAll}
                  aria-label="Select all rows"
                />
              </span>
            ) : null}
            {columns != null ? (
              columns.map((col) => (
                <div
                  key={col.key}
                  style={columnStyle(col)}
                  className={cn(
                    columnCellClass(col),
                    "text-[12px] font-semibold uppercase tracking-wide text-text-muted",
                  )}
                >
                  {col.header}
                </div>
              ))
            ) : (
              <div className="min-w-0 flex-1 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
                Name
              </div>
            )}
            {rowActions != null ? (
              <div className="shrink-0 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
                Actions
              </div>
            ) : null}
          </div>
          <ul aria-label={noun} className="divide-y divide-border-subtle">
            {items.map((item) => {
              const id = getId(item);
              const canSelect = isSelectable ? isSelectable(item) : true;
              return (
                <li
                  key={id}
                  className={cn(
                    "flex items-center gap-3 px-4 py-3",
                    "transition-colors duration-150 hover:bg-bg-hover/55",
                    selected.has(id) && "bg-accent-dim/35",
                    onRowClick != null && "cursor-pointer",
                  )}
                  tabIndex={onRowClick != null ? 0 : undefined}
                  onClick={
                    onRowClick != null ? () => onRowClick(item) : undefined
                  }
                  onKeyDown={
                    onRowClick != null
                      ? (e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            onRowClick(item);
                          }
                        }
                      : undefined
                  }
                >
                  {canSelect && onDeleteSelected ? (
                    <span
                      role="none"
                      onClick={(e) => e.stopPropagation()}
                      className="shrink-0"
                    >
                      <Checkbox
                        checked={selected.has(id)}
                        onCheckedChange={() => toggle(id)}
                        aria-label={`Select ${id}`}
                      />
                    </span>
                  ) : null}
                  {columns != null ? (
                    columns.map((col) => (
                      <div
                        key={col.key}
                        style={columnStyle(col)}
                        className={columnCellClass(col)}
                      >
                        {col.render(item)}
                      </div>
                    ))
                  ) : (
                    <div className="min-w-0 flex-1">
                      {renderRow != null ? renderRow(item) : null}
                    </div>
                  )}
                  {rowActions != null ? (
                    <span
                      role="none"
                      onClick={(e) => e.stopPropagation()}
                      className="shrink-0"
                    >
                      {rowActions(item)}
                    </span>
                  ) : null}
                </li>
              );
            })}
          </ul>
          <nav
            aria-label={`${noun} pagination`}
            className="flex items-center justify-between gap-3 border-t border-border-subtle bg-bg-1/60 px-4 py-2.5"
          >
            <p className="text-[13px] text-text-muted">
              Showing <span className="tabular-nums">{rangeStart}</span>-
              <span className="tabular-nums">{rangeEnd}</span>
              {total != null ? (
                <>
                  {" "}
                  of <span className="tabular-nums">{total}</span>
                </>
              ) : null}
            </p>
            <div className="flex gap-2">
              <Button
                variant="secondary"
                size="sm"
                disabled={!canPrev}
                onClick={() => onPageChange(Math.max(0, offset - limit))}
              >
                <ChevronLeft aria-hidden="true" size={14} />
                Previous
              </Button>
              <Button
                variant="secondary"
                size="sm"
                disabled={!canNext}
                onClick={() => onPageChange(offset + limit)}
              >
                Next
                <ChevronRight aria-hidden="true" size={14} />
              </Button>
            </div>
          </nav>
        </div>
      ) : null}

      {selected.size > 0 && onDeleteSelected ? (
        <div
          className="primer-popover sticky bottom-4 z-10 mx-auto flex items-center gap-3 rounded-lg border border-border-subtle bg-bg-elev px-4 py-2.5 shadow-[var(--shadow-elev)]"
          data-state="open"
          data-testid="bulk-bar"
        >
          <span className="text-[13px] text-text">
            <span className="tabular-nums">{selected.size}</span> selected
          </span>
          <Button
            variant="danger"
            size="sm"
            onClick={() => setConfirmOpen(true)}
          >
            <Trash2 aria-hidden="true" size={14} />
            Delete selected
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setSelected(new Set())}
          >
            <X aria-hidden="true" size={14} />
            Clear
          </Button>
        </div>
      ) : null}

      <ConfirmDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={`Delete ${selected.size} ${singular}${selected.size === 1 ? "" : "s"}?`}
        description="This removes the selected rows. This cannot be undone."
        confirmLabel="Delete"
        busy={bulkBusy}
        error={bulkError}
        onConfirm={confirmBulkDelete}
      />
    </div>
  );
}
