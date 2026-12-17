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
  /** Primary "+ New ..." action; omit to hide. */
  onNew?: () => void;
  newLabel?: string;
  renderRow: (item: T) => ReactNode;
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
// count + debounced search + filters + primary action, per-row selection
// with a bulk-delete bar, server-offset pagination, and skeleton / error /
// empty states. Pages supply data and row rendering; this owns selection,
// pagination chrome, and the loading/error/empty presentation.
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
  onNew,
  newLabel,
  renderRow,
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

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <header className="flex flex-wrap items-center gap-3">
        <h1 className="text-[18px] font-semibold text-text">{title}</h1>
        {total != null ? (
          <Badge tone="neutral">
            <span className="tabular-nums">{total}</span> {noun}
          </Badge>
        ) : null}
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
                className="h-9 w-56 rounded-md border border-border-control bg-bg-1 pl-8 pr-3 text-[14px] text-text placeholder:text-text-muted"
              />
            </div>
          ) : null}
          {filters}
          {onNew ? (
            <Button variant="primary" onClick={onNew}>
              <Plus aria-hidden="true" size={15} />
              {newLabel ?? `New ${singular}`}
            </Button>
          ) : null}
        </div>
      </header>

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
        <div className="flex flex-col gap-1">
          {selectable.length > 0 ? (
            <div className="flex items-center gap-2 px-2 pb-1">
              <Checkbox
                checked={
                  allSelected ? true : someSelected ? "indeterminate" : false
                }
                onCheckedChange={toggleAll}
                aria-label="Select all rows"
              />
              <span className="text-[12px] text-text-muted">Select all</span>
            </div>
          ) : null}
          <ul aria-label={noun} className="flex flex-col gap-1">
            {items.map((item) => {
              const id = getId(item);
              const canSelect = isSelectable ? isSelectable(item) : true;
              return (
                <li
                  key={id}
                  className={cn(
                    "flex items-center gap-3 rounded-md border border-border-subtle bg-bg-1 px-3 py-2.5",
                    "transition-colors duration-150 hover:border-border-control hover:bg-bg-hover/50",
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
                    <span role="none" onClick={(e) => e.stopPropagation()}>
                      <Checkbox
                        checked={selected.has(id)}
                        onCheckedChange={() => toggle(id)}
                        aria-label={`Select ${id}`}
                      />
                    </span>
                  ) : null}
                  <div className="min-w-0 flex-1">{renderRow(item)}</div>
                  {rowActions != null ? (
                    <span role="none" onClick={(e) => e.stopPropagation()}>
                      {rowActions(item)}
                    </span>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}

      {items.length > 0 ? (
        <nav
          aria-label={`${noun} pagination`}
          className="mt-auto flex items-center justify-between gap-3 pt-2"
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
