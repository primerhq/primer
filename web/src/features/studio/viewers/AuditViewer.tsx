// The audit viewer: the session's FULL raw record log, never folded. Pages
// load through @tanstack/react-query's infinite query and render through
// @tanstack/react-virtual, so thousands of records stay at 60fps. A filter
// bar (search + kind chips) narrows the rows in memory; every row expands
// into its raw JSON payload; "Open session" jumps to the session tab.
import { useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useVirtualizer } from "@tanstack/react-virtual";
import { ChevronRight, MessageSquare } from "lucide-react";
import { apiGet, readRefusal } from "@/api/client";
import { Banner, Button, EmptyState, Input, Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";

interface LogRow {
  seq?: number;
  kind?: string;
  created_at?: string;
  ts?: string;
  node_id?: string | null;
  payload?: Record<string, unknown>;
  [key: string]: unknown;
}

interface MessagesPage {
  items: LogRow[];
  total?: number;
  offset?: number;
  limit?: number;
}

const PAGE_SIZE = 500;

// The kind -> chip mapping. A kind no chip names stays visible under "All"
// only; nothing is ever dropped.
const CHIP_KINDS: Record<string, ReadonlySet<string>> = {
  Turns: new Set([
    "user_input",
    "steer",
    "assistant_token",
    "reasoning",
    "done",
    "cancelled",
  ]),
  Tools: new Set(["tool_call", "tool_result", "external_tool_call"]),
  LLM: new Set(["llm_call"]),
  Approvals: new Set(["yielded", "resumed"]),
  Errors: new Set(["error"]),
};
const CHIPS = ["All", "Turns", "Tools", "LLM", "Approvals", "Errors"] as const;
type Chip = (typeof CHIPS)[number];

function rowLabel(row: LogRow): string {
  const kind = row.kind ?? "record";
  return kind;
}

function rowSummary(row: LogRow): string {
  const p = row.payload ?? {};
  if (typeof p.text === "string") return p.text;
  if (typeof p.tool_name === "string") return p.tool_name;
  if (typeof p.model === "string") return p.model;
  if (typeof p.error === "string") return p.error;
  return "";
}

export interface AuditViewerProps {
  wid: string;
  sid: string;
}

export function AuditViewer({ wid, sid }: AuditViewerProps) {
  const navigate = useNavigate();
  const [chip, setChip] = useState<Chip>("All");
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const parentRef = useRef<HTMLDivElement>(null);

  const logQuery = useInfiniteQuery({
    queryKey: ["audit-log", sid],
    queryFn: ({ pageParam, signal }) =>
      apiGet<MessagesPage>(
        `/sessions/${encodeURIComponent(sid)}/messages?limit=${PAGE_SIZE}&offset=${pageParam}`,
        { signal },
      ),
    initialPageParam: 0,
    getNextPageParam: (last, _all, pagesSeen) => {
      const total = last.total ?? 0;
      const loaded = pagesSeen * PAGE_SIZE;
      return loaded < total ? loaded : undefined;
    },
    enabled: sid !== "",
  });

  const rows = useMemo(
    () => logQuery.data?.pages.flatMap((p) => p.items) ?? [],
    [logQuery.data],
  );

  const filtered = useMemo(() => {
    const needle = search.trim().toLowerCase();
    const kinds = chip === "All" ? null : CHIP_KINDS[chip];
    return rows.filter((row) => {
      if (kinds != null && !kinds.has(row.kind ?? "")) return false;
      if (needle === "") return true;
      const hay =
        `${rowLabel(row)} ${rowSummary(row)} ${row.seq ?? ""}`.toLowerCase();
      return hay.includes(needle);
    });
  }, [rows, chip, search]);

  const virtualizer = useVirtualizer({
    count: filtered.length,
    getScrollElement: () => parentRef.current,
    estimateSize: () => 44,
    overscan: 10,
  });

  const toggleExpand = (index: number): void => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  };

  if (logQuery.isPending) {
    return (
      <div className="flex flex-col gap-2 p-4" data-testid="audit-loading">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-8 w-full" />
        <Skeleton className="h-8 w-full" />
        <Skeleton className="h-8 w-2/3" />
      </div>
    );
  }
  if (logQuery.error != null) {
    return (
      <div className="p-4">
        <Banner
          tone="danger"
          title="Could not read the audit log"
          onRetry={() => void logQuery.refetch()}
        >
          {readRefusal(logQuery.error).message}
        </Banner>
      </div>
    );
  }

  const hasMore = logQuery.hasNextPage;

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="audit-viewer">
      <div className="flex shrink-0 flex-col gap-2 border-b border-border-subtle p-3">
        <div className="flex items-center gap-2">
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search the log..."
            aria-label="Search the audit log"
            className="max-w-[320px]"
          />
          <span className="flex-1" />
          <Button
            variant="secondary"
            size="sm"
            onClick={() =>
              navigate(
                `/studio/w/${encodeURIComponent(wid)}/s/${encodeURIComponent(sid)}`,
              )
            }
          >
            Open session
          </Button>
        </div>
        <fieldset
          aria-label="Filter records"
          className="m-0 flex min-w-0 flex-wrap gap-1 border-0 p-0"
        >
          {CHIPS.map((c) => (
            <button
              key={c}
              type="button"
              aria-pressed={chip === c}
              onClick={() => setChip(c)}
              className={cn(
                "rounded-full border px-3 py-1 text-[12px]",
                chip === c
                  ? "border-accent-border bg-accent-dim text-accent"
                  : "border-border-control text-text-secondary hover:bg-bg-hover",
              )}
            >
              {c}
            </button>
          ))}
        </fieldset>
      </div>

      {filtered.length === 0 ? (
        <EmptyState
          icon={MessageSquare}
          heading={rows.length === 0 ? "No records yet" : "No records match"}
          guidance={
            rows.length === 0
              ? "This session has not recorded anything yet."
              : "Try a different search or filter chip."
          }
        />
      ) : (
        <>
          <div ref={parentRef} className="min-h-0 flex-1 overflow-auto">
            <div
              className="relative min-w-full"
              style={{ height: `${virtualizer.getTotalSize()}px` }}
            >
              {virtualizer.getVirtualItems().map((vRow) => {
                const row = filtered[vRow.index];
                if (row == null) return null;
                const isExpanded = expanded.has(vRow.index);
                return (
                  <div
                    key={vRow.key}
                    data-index={vRow.index}
                    ref={virtualizer.measureElement}
                    className="absolute top-0 left-0 w-full"
                    style={{ transform: `translateY(${vRow.start}px)` }}
                  >
                    <button
                      type="button"
                      onClick={() => toggleExpand(vRow.index)}
                      aria-expanded={isExpanded}
                      className="flex w-full items-center gap-2 border-b border-border-subtle px-3 py-2 text-left hover:bg-bg-hover"
                    >
                      <ChevronRight
                        aria-hidden="true"
                        size={14}
                        className={cn(
                          "shrink-0 text-text-muted",
                          isExpanded && "rotate-90",
                        )}
                      />
                      <span className="w-14 shrink-0 font-mono text-[12px] tabular-nums text-text-muted">
                        {row.seq ?? "-"}
                      </span>
                      <span className="w-32 shrink-0 truncate font-mono text-[12px] text-accent">
                        {rowLabel(row)}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-[13px] text-text-secondary">
                        {rowSummary(row)}
                      </span>
                      <span className="shrink-0 text-[12px] text-text-muted">
                        {row.created_at ?? row.ts ?? ""}
                      </span>
                    </button>
                    {isExpanded ? (
                      <pre className="max-h-64 overflow-auto border-b border-border-subtle bg-bg-1 p-3 font-mono text-[12px] text-text-secondary">
                        {JSON.stringify(row, null, 2)}
                      </pre>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </div>
          {hasMore ? (
            <div className="flex shrink-0 justify-center border-t border-border-subtle p-2">
              <Button
                variant="ghost"
                size="sm"
                busy={logQuery.isFetchingNextPage}
                onClick={() => void logQuery.fetchNextPage()}
              >
                Load more records
              </Button>
            </div>
          ) : null}
        </>
      )}
    </div>
  );
}
