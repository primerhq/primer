import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { Badge, Button, Select, Skeleton } from "@/components/ui";
import { ChevronDown, ChevronRight, X } from "lucide-react";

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

// Strip RST/markdown backticks (``id`` -> id, `foo` -> foo) and collapse
// newlines so a description reads as a crisp one-line preview.
function cleanDoc(text?: string): string {
  if (!text) return "";
  return text
    .replace(/``([^`]*)``/g, "$1")
    .replace(/`([^`]*)`/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

// The structured parameter list from a JSON schema's properties/required.
function ParametersList({ schema }: { schema: Record<string, unknown> }) {
  const props = schema.properties;
  if (props == null || typeof props !== "object") return null;
  const required = Array.isArray(schema.required)
    ? (schema.required as unknown[])
    : [];
  const entries = Object.entries(
    props as Record<string, Record<string, unknown>>,
  );
  if (entries.length === 0) return null;
  return (
    <div className="flex flex-col gap-1.5">
      <p className="text-[12px] font-semibold uppercase tracking-wide text-text-muted">
        Parameters
      </p>
      {entries.map(([name, prop]) => (
        <div
          key={name}
          className="flex flex-wrap items-center gap-2 text-[13px]"
        >
          <span className="font-mono text-text">{name}</span>
          {typeof prop.type === "string" ? (
            <Badge tone="neutral">{prop.type}</Badge>
          ) : null}
          {required.includes(name) ? <Badge tone="warn">required</Badge> : null}
          {typeof prop.description === "string" ? (
            <span className="text-text-secondary">
              {cleanDoc(prop.description)}
            </span>
          ) : null}
        </div>
      ))}
    </div>
  );
}

// A read-only catalogue of every tool the platform exposes. Search and the
// toolset filter narrow it client-side; toolset groups collapse/expand and
// each tool expands to its description, parameters and raw schema. No internal
// codegen counts or access jargon leaks into the copy.
export function ToolsPage() {
  const [filter, setFilter] = useState("");
  const [selectedToolset, setSelectedToolset] = useState("all");
  const [openTools, setOpenTools] = useState<Set<string>>(new Set());
  const [groupOverrides, setGroupOverrides] = useState<Map<string, boolean>>(
    new Map(),
  );

  const catalogue = useQuery({
    queryKey: ["platform", "/tools"],
    queryFn: ({ signal }) => apiGet<CatalogResponse>("/tools", { signal }),
    refetchInterval: false,
  });

  const entries = catalogue.data?.items ?? [];
  const needle = filter.trim().toLowerCase();
  const totalTools = entries.reduce(
    (sum, entry) => sum + (entry.tools?.length ?? 0),
    0,
  );

  const visible = useMemo(() => {
    let list = entries;
    if (selectedToolset !== "all") {
      list = list.filter((entry) => String(entry.id ?? "") === selectedToolset);
    }
    if (needle) {
      list = list
        .map((entry) => ({
          ...entry,
          tools: (entry.tools ?? []).filter(
            (tool) =>
              (tool.id ?? "").toLowerCase().includes(needle) ||
              (tool.description ?? "").toLowerCase().includes(needle),
          ),
        }))
        .filter((entry) => (entry.tools ?? []).length > 0);
    }
    return list;
  }, [entries, selectedToolset, needle]);

  // Smart default expansion: small catalogues (or any active filter) keep
  // every matching group open; a large unfiltered catalogue opens only the
  // first group so 300+ tools never dump as an endless wall.
  const defaultAllOpen =
    totalTools <= 25 || needle !== "" || selectedToolset !== "all";
  const defaultOpenIds = new Set(
    (defaultAllOpen ? visible : visible.slice(0, 1)).map((entry) =>
      String(entry.id ?? ""),
    ),
  );
  const isGroupOpen = (id: string) => {
    const override = groupOverrides.get(id);
    return override !== undefined ? override : defaultOpenIds.has(id);
  };
  const toggleGroup = (id: string) => {
    setGroupOverrides((prev) => {
      const next = new Map(prev);
      next.set(id, !((prev.get(id) ?? defaultOpenIds.has(id)) as boolean));
      return next;
    });
  };
  const setAllGroups = (open: boolean) => {
    setGroupOverrides((prev) => {
      const next = new Map(prev);
      for (const entry of visible) next.set(String(entry.id ?? ""), open);
      return next;
    });
  };

  const toggleTool = (key: string) => {
    setOpenTools((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const toolsetOptions = [
    { value: "all", label: "All toolsets" },
    ...entries.map((entry) => ({
      value: String(entry.id ?? ""),
      label: `${entry.label || entry.id} (${entry.tools?.length ?? 0})`,
    })),
  ];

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
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-[18px] font-semibold text-text">Tools</h1>
        <Badge tone="neutral">
          <span className="tabular-nums">{totalTools}</span> tools
        </Badge>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <div className="relative">
            <input
              type="search"
              aria-label="Filter tools"
              placeholder="Filter tools..."
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              className="h-9 w-56 rounded-md border border-border-control bg-bg-1 px-3 pr-8 text-[14px] text-text placeholder:text-text-muted"
            />
            {filter ? (
              <button
                type="button"
                aria-label="Clear tools filter"
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-0.5 text-text-muted hover:bg-bg-hover hover:text-text"
                onClick={() => setFilter("")}
              >
                <X aria-hidden="true" size={14} />
              </button>
            ) : null}
          </div>
          <Select
            aria-label="Filter by toolset"
            options={toolsetOptions}
            value={selectedToolset}
            onValueChange={setSelectedToolset}
            className="w-48"
          />
          {visible.length > 1 ? (
            <>
              <Button
                variant="secondary"
                size="sm"
                onClick={() => setAllGroups(true)}
              >
                Expand all
              </Button>
              <Button
                variant="secondary"
                size="sm"
                onClick={() => setAllGroups(false)}
              >
                Collapse all
              </Button>
            </>
          ) : null}
        </div>
      </div>

      {visible.length === 0 ? (
        <p className="text-[13px] text-text-muted">
          {needle
            ? "No tools match your filter."
            : "No tools are available yet."}
        </p>
      ) : (
        <div className="flex flex-col gap-3">
          {visible.map((entry) => {
            const groupId = String(entry.id ?? "");
            const open = isGroupOpen(groupId);
            const count = (entry.tools ?? []).length;
            return (
              <div
                key={groupId}
                className="overflow-hidden rounded-xl border border-border-subtle bg-bg-1/75 shadow-[inset_0_1px_0_oklch(1_0_0/0.06),var(--shadow-sm)]"
              >
                <button
                  type="button"
                  aria-expanded={open}
                  className="flex w-full items-center gap-2.5 bg-bg-2/50 px-4 py-3 text-left transition-colors duration-150 hover:bg-bg-hover/60"
                  onClick={() => toggleGroup(groupId)}
                >
                  {open ? (
                    <ChevronDown
                      aria-hidden="true"
                      size={16}
                      className="shrink-0 text-text-muted"
                    />
                  ) : (
                    <ChevronRight
                      aria-hidden="true"
                      size={16}
                      className="shrink-0 text-text-muted"
                    />
                  )}
                  <span className="text-[14px] font-semibold text-text">
                    {entry.label || entry.id}
                  </span>
                  {entry.builtin ? (
                    <Badge tone="neutral">built in</Badge>
                  ) : null}
                  {entry.available === false ? (
                    <Badge tone="warn">unavailable</Badge>
                  ) : null}
                  <span className="ml-auto shrink-0">
                    <Badge tone="neutral">
                      <span className="tabular-nums">{count}</span>{" "}
                      {count === 1 ? "tool" : "tools"}
                    </Badge>
                  </span>
                </button>
                {entry.available === false && entry.unavailable_reason ? (
                  <p className="border-t border-border-subtle px-4 py-2 text-[12px] text-text-muted">
                    {entry.unavailable_reason}
                  </p>
                ) : null}
                {open ? (
                  <ul
                    aria-label={`Tools in ${entry.label ?? entry.id}`}
                    className="divide-y divide-border-subtle border-t border-border-subtle"
                  >
                    {(entry.tools ?? []).map((tool) => {
                      const key = `${groupId}:${tool.id ?? ""}`;
                      const toolOpen = openTools.has(key);
                      return (
                        <li key={key}>
                          <button
                            type="button"
                            aria-expanded={toolOpen}
                            className="flex w-full items-start gap-3 px-4 py-2.5 text-left transition-colors duration-150 hover:bg-bg-hover/50"
                            onClick={() => toggleTool(key)}
                          >
                            <span className="flex shrink-0 items-center gap-2 sm:w-[260px]">
                              {toolOpen ? (
                                <ChevronDown
                                  aria-hidden="true"
                                  size={14}
                                  className="shrink-0 text-text-muted"
                                />
                              ) : (
                                <ChevronRight
                                  aria-hidden="true"
                                  size={14}
                                  className="shrink-0 text-text-muted"
                                />
                              )}
                              <span className="font-mono text-[13px] font-medium text-text">
                                {tool.id}
                              </span>
                            </span>
                            <span className="min-w-0 flex-1">
                              <span className="line-clamp-1 text-[13px] text-text-secondary">
                                {cleanDoc(tool.description)}
                              </span>
                            </span>
                          </button>
                          {toolOpen && tool.input_schema ? (
                            <div className="space-y-3 border-t border-border-subtle bg-bg-2/40 px-5 py-4">
                              {tool.description ? (
                                <p className="text-[13px] leading-relaxed text-text-secondary">
                                  {cleanDoc(tool.description)}
                                </p>
                              ) : null}
                              <ParametersList schema={tool.input_schema} />
                              <pre
                                data-testid="tool-schema"
                                className="max-h-64 overflow-auto rounded-md border border-border-subtle bg-bg-1 p-3 font-mono text-[12px] text-text-secondary"
                              >
                                {JSON.stringify(tool.input_schema, null, 2)}
                              </pre>
                            </div>
                          ) : null}
                        </li>
                      );
                    })}
                  </ul>
                ) : null}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
