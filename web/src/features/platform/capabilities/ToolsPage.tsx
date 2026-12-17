import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { Badge, Skeleton } from "@/components/ui";
import { ChevronDown, ChevronRight } from "lucide-react";

interface CatalogTool {
  id?: string;
  description?: string;
  input_schema?: Record<string, unknown>;
}

interface CatalogEntry {
  id?: string;
  label?: string;
  builtin?: boolean;
  available?: boolean;
  unavailable_reason?: string;
  tools?: CatalogTool[];
}

interface CatalogResponse {
  items?: CatalogEntry[];
}

// A read-only catalogue of every tool the platform exposes. Search filters
// client-side; each tool expands to show its parameter schema. No internal
// codegen counts or access jargon leaks into the copy.
export function ToolsPage() {
  const [filter, setFilter] = useState("");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());

  const catalogue = useQuery({
    queryKey: ["platform", "/tools"],
    queryFn: ({ signal }) => apiGet<CatalogResponse>("/tools", { signal }),
    refetchInterval: false,
  });

  const entries = catalogue.data?.items ?? [];
  const needle = filter.trim().toLowerCase();

  const visible = useMemo(() => {
    if (!needle) return entries;
    return entries
      .map((entry) => ({
        ...entry,
        tools: (entry.tools ?? []).filter(
          (tool) =>
            (tool.id ?? "").toLowerCase().includes(needle) ||
            (tool.description ?? "").toLowerCase().includes(needle),
        ),
      }))
      .filter((entry) => entry.tools && entry.tools.length > 0);
  }, [entries, needle]);

  const toggle = (key: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  if (catalogue.isLoading) {
    return (
      <div className="flex flex-col gap-2" data-testid="tools-loading">
        {/* The heading carries every state: a screen-reader landmark must
            not appear and disappear while the catalogue loads. */}
        <h1 className="text-[18px] font-semibold text-text">Tools</h1>
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  if (catalogue.error) {
    return (
      <div className="flex flex-col gap-3">
        <h1 className="text-[18px] font-semibold text-text">Tools</h1>
        <p className="text-[13px] text-danger">
          Could not load the tool catalogue.
        </p>
        <button
          type="button"
          className="self-start rounded-md border border-border-control bg-bg-2 px-3 py-1.5 text-[13px] text-text hover:bg-bg-hover"
          onClick={() => catalogue.refetch()}
        >
          Retry
        </button>
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <div className="flex items-center gap-3">
        <h1 className="text-[18px] font-semibold text-text">Tools</h1>
        <input
          type="search"
          aria-label="Filter tools"
          placeholder="Filter tools..."
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          className="h-9 w-64 rounded-md border border-border-control bg-bg-1 px-3 text-[14px] text-text placeholder:text-text-muted"
        />
      </div>

      {visible.length === 0 ? (
        <p className="text-[13px] text-text-muted">
          {needle
            ? "No tools match your filter."
            : "No tools are available yet."}
        </p>
      ) : (
        <div className="flex flex-col gap-4">
          {visible.map((entry) => (
            <section
              key={String(entry.id ?? "")}
              aria-label={entry.label ?? entry.id}
              className="flex flex-col gap-1"
            >
              <div className="flex items-center gap-2">
                <h2 className="text-[14px] font-semibold text-text">
                  {entry.label || entry.id}
                </h2>
                {entry.builtin ? <Badge tone="neutral">built in</Badge> : null}
                {entry.available === false ? (
                  <Badge tone="warn">unavailable</Badge>
                ) : null}
              </div>
              {entry.available === false && entry.unavailable_reason ? (
                <p className="text-[12px] text-text-muted">
                  {entry.unavailable_reason}
                </p>
              ) : null}
              <ul
                className="flex flex-col gap-1"
                aria-label={`Tools in ${entry.label ?? entry.id}`}
              >
                {(entry.tools ?? []).map((tool) => {
                  const key = `${String(entry.id ?? "")}:${tool.id ?? ""}`;
                  const isOpen = expanded.has(key);
                  return (
                    <li
                      key={key}
                      className="rounded-md border border-border-subtle bg-bg-1"
                    >
                      <button
                        type="button"
                        aria-expanded={isOpen}
                        className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-bg-hover"
                        onClick={() => toggle(key)}
                      >
                        {isOpen ? (
                          <ChevronDown
                            aria-hidden="true"
                            size={15}
                            className="shrink-0 text-text-muted"
                          />
                        ) : (
                          <ChevronRight
                            aria-hidden="true"
                            size={15}
                            className="shrink-0 text-text-muted"
                          />
                        )}
                        <span className="text-[14px] text-text">{tool.id}</span>
                        {tool.description ? (
                          <span className="truncate text-[13px] text-text-secondary">
                            {tool.description}
                          </span>
                        ) : null}
                      </button>
                      {isOpen && tool.input_schema ? (
                        <pre
                          className="max-h-64 overflow-auto border-t border-border-subtle bg-bg-2 p-3 text-[12px] text-text-secondary"
                          data-testid="tool-schema"
                        >
                          {JSON.stringify(tool.input_schema, null, 2)}
                        </pre>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </div>
      )}
    </div>
  );
}
