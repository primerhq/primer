import { lazy, Suspense, useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { apiDelete, apiGet, apiPost, readRefusal } from "@/api/client";
import {
  Badge,
  Button,
  FormField,
  Input,
  Select,
  Skeleton,
  Switch,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
  Textarea,
} from "@/components/ui";
import {
  ArrowLeft,
  ChevronDown,
  ChevronRight,
  Plus,
  Wrench,
  X,
} from "lucide-react";
import {
  EntityListPage,
  KeyValueEditor,
  useBulkDelete,
  useEditRow,
  useEntityPage,
} from "../shared";
import type { KeyValueRow } from "../shared";
import { PythonToolHelp } from "./PythonToolHelp";

interface ToolsetRow {
  id?: string | null;
  provider?: string;
  config?: Record<string, unknown> | null;
  builtin?: boolean;
  label?: string;
  tagline?: string;
}

interface AuthStatus {
  toolset_id?: string;
  mode?: string;
  state?: string;
  reason?: string | null;
  expires_at?: string | null;
  per_user?: boolean;
}

const TRANSPORTS = ["stdio", "http", "sse"] as const;

// What the configuration form shows of a row.
function toForm(row: ToolsetRow) {
  const config = (row.config ?? {}) as Record<string, unknown>;
  const inner = (
    row.provider === "mcp" ? (config.config ?? {}) : config
  ) as Record<string, unknown>;
  return {
    provider: row.provider ?? "mcp",
    transport: String(config.transport ?? "stdio"),
    command: Array.isArray(inner.command)
      ? (inner.command as string[]).join("\n")
      : "",
    url: typeof inner.url === "string" ? inner.url : "",
    envRows: rowsFromRecord(inner.env),
    headerRows: rowsFromRecord(inner.headers),
    source: typeof config.source === "string" ? config.source : "",
    allowNetwork: Boolean(config.allow_network),
  };
}

// The body the form sends for what it shows. `env` and `headers` are sent even
// when empty, so that removing the last entry removes it.
function toBody(form: ReturnType<typeof toForm>) {
  const { provider, transport } = form;
  const env = recordFromRows(form.envRows);
  if (provider === "python") {
    const { source, allowNetwork } = form;
    return {
      provider,
      config: { source, allow_network: allowNetwork, env },
    };
  }
  // An internal toolset takes no configuration at all.
  if (provider !== "mcp") return { provider };
  const server =
    transport === "stdio"
      ? {
          command: form.command
            .split("\n")
            .map((c) => c.trim())
            .filter(Boolean),
          env,
        }
      : { url: form.url.trim(), headers: recordFromRows(form.headerRows) };
  return { provider, config: { transport, config: server } };
}

// ---- list -----------------------------------------------------------------

// The core platform toolsets, rendered as a card grid in the "Built in" tab;
// every other built-in item is an API route toolset (a collapsible section).
const CORE_TOOLSET_IDS = [
  "system",
  "workspaces",
  "collections",
  "misc",
  "web",
  "trigger",
  "workspace_ext",
  "crud",
  "stored_files",
  "artifacts",
  "diagnostics",
];

function isCoreToolset(toolset: ToolsetRow): boolean {
  return CORE_TOOLSET_IDS.includes(String(toolset.id ?? ""));
}

function ToolsetList() {
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [tab, setTab] = useState("custom");
  const page = useEntityPage<ToolsetRow>({ path: "/toolsets", search, offset });
  const bulkDelete = useBulkDelete("/toolsets");

  // Built-in toolsets: read-only, shown in the "Built in" tab.
  const builtins = useQuery({
    queryKey: ["platform", "/toolsets", "builtin"],
    queryFn: ({ signal }) =>
      apiGet<{ items: ToolsetRow[] }>("/toolsets/builtin", { signal }),
  });

  const total = page.data?.total ?? null;
  const builtinItems = builtins.data?.items ?? [];

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      {/* The top page header: always visible above the tabs. */}
      <header className="flex flex-wrap items-center gap-3">
        <h1 className="text-[18px] font-semibold text-text">Toolsets</h1>
        {total != null ? (
          <Badge tone="neutral">
            <span className="tabular-nums">{total}</span>{" "}
            {total === 1 ? "toolset" : "toolsets"}
          </Badge>
        ) : null}
        <div className="ml-auto">
          <Button
            variant="primary"
            onClick={() => navigate("/platform/toolsets/new")}
          >
            <Plus aria-hidden="true" size={15} />
            New toolset
          </Button>
        </div>
      </header>

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="custom">
            Custom{" "}
            {total != null ? (
              <Badge tone="neutral">
                <span className="tabular-nums">{total}</span>
              </Badge>
            ) : null}
          </Tab>
          <Tab value="builtin">
            Built in{" "}
            <Badge tone="neutral">
              <span className="tabular-nums">{builtinItems.length}</span>
            </Badge>
          </Tab>
        </TabsList>

        <TabPanel value="custom">
          <EntityListPage<ToolsetRow>
            title="Toolsets"
            noun="toolsets"
            singular="toolset"
            total={total}
            items={page.data?.items ?? []}
            getId={(row) => String(row.id ?? "")}
            loading={page.isLoading}
            error={page.error}
            onRetry={() => page.refetch()}
            onSearch={(q) => {
              setSearch(q);
              setOffset(0);
            }}
            hideTitle
            columns={[
              {
                key: "toolset",
                header: "Toolset",
                render: (row) => (
                  <span className="flex flex-col gap-0.5">
                    <span className="text-[14px] font-medium text-text">
                      {row.id}
                    </span>
                    {row.tagline ? (
                      <span className="line-clamp-1 text-[13px] text-text-secondary">
                        {row.tagline}
                      </span>
                    ) : null}
                  </span>
                ),
              },
              {
                key: "provider",
                header: "Provider",
                render: (row) => (
                  <Badge tone="info">{row.provider ?? "?"}</Badge>
                ),
              },
              {
                key: "transport",
                header: "Transport / Details",
                hideOnMobile: true,
                render: (row) => {
                  const config = (row.config ?? {}) as Record<string, unknown>;
                  const transport =
                    typeof config.transport === "string"
                      ? config.transport
                      : null;
                  if (transport) {
                    return <Badge tone="neutral">{transport}</Badge>;
                  }
                  const inner = (config.config ?? {}) as Record<
                    string,
                    unknown
                  >;
                  const command = Array.isArray(inner.command)
                    ? (inner.command as string[]).join(" ")
                    : null;
                  const url = typeof inner.url === "string" ? inner.url : null;
                  const preview = command ?? url;
                  return preview ? (
                    <span className="block truncate font-mono text-[12px] text-text-muted">
                      {preview}
                    </span>
                  ) : (
                    <span className="text-[13px] text-text-muted">-</span>
                  );
                },
              },
            ]}
            onRowClick={(row) =>
              navigate(
                `/platform/toolsets/${encodeURIComponent(String(row.id ?? ""))}`,
              )
            }
            onDeleteSelected={bulkDelete}
            offset={offset}
            limit={50}
            onPageChange={setOffset}
            emptyHeading="No toolsets yet"
            emptyGuidance="A toolset exposes tools to agents over MCP, Python, or internally."
          />
        </TabPanel>

        <TabPanel value="builtin">
          <BuiltInToolsets items={builtinItems} loading={builtins.isLoading} />
        </TabPanel>
      </Tabs>
    </div>
  );
}

// One built-in toolset card. Core cards get a "core" badge and a two-line
// tagline; API route cards get a "route" badge and a one-line tagline.
function BuiltinCard({
  toolset,
  core,
}: {
  toolset: ToolsetRow;
  core?: boolean;
}) {
  const navigate = useNavigate();
  const id = String(toolset.id ?? "");
  return (
    <button
      type="button"
      className="rounded-xl border border-border-subtle bg-bg-1/75 p-4 text-left shadow-[inset_0_1px_0_oklch(1_0_0/0.06)] transition-colors duration-150 hover:border-border-control hover:bg-bg-hover/50"
      onClick={() => navigate(`/platform/toolsets/${encodeURIComponent(id)}`)}
    >
      <span className="flex items-center gap-2">
        <Wrench
          aria-hidden="true"
          size={16}
          className="shrink-0 text-text-muted"
        />
        <span className="text-[14px] font-medium text-text">
          {toolset.label || toolset.id}
        </span>
        <Badge tone="neutral">{core ? "core" : "route"}</Badge>
      </span>
      {toolset.tagline ? (
        <span
          className={
            core
              ? "mt-1.5 line-clamp-2 block text-[13px] text-text-secondary"
              : "mt-1.5 line-clamp-1 block text-[13px] text-text-secondary"
          }
        >
          {toolset.tagline}
        </span>
      ) : null}
    </button>
  );
}

// The "Built in" tab: a clearable search over the built-in toolsets, split
// into the core platform grid and a collapsible API route section.
function BuiltInToolsets({
  items,
  loading,
}: {
  items: ToolsetRow[];
  loading: boolean;
}) {
  const [filter, setFilter] = useState("");
  const [apiOpen, setApiOpen] = useState(false);

  const needle = filter.trim().toLowerCase();
  const filtered = needle
    ? items.filter((t) => {
        const id = String(t.id ?? "").toLowerCase();
        const label = String(t.label ?? "").toLowerCase();
        const tagline = String(t.tagline ?? "").toLowerCase();
        return (
          id.includes(needle) ||
          label.includes(needle) ||
          tagline.includes(needle)
        );
      })
    : items;

  const core = filtered.filter(isCoreToolset);
  const apiRoutes = filtered.filter((t) => !isCoreToolset(t));

  // The API route section expands automatically while searching.
  const showApi = needle !== "" || apiOpen;

  if (loading) {
    return (
      <div className="flex flex-col gap-2">
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-10 w-full" />
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-5">
      <div className="relative max-w-md">
        <input
          type="search"
          aria-label="Filter built-in toolsets"
          placeholder="Filter built-in toolsets..."
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          className="h-9 w-full rounded-md border border-border-control bg-bg-1 px-3 pr-8 text-[14px] text-text placeholder:text-text-muted"
        />
        {filter ? (
          <button
            type="button"
            aria-label="Clear built-in filter"
            className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-0.5 text-text-muted hover:bg-bg-hover hover:text-text"
            onClick={() => setFilter("")}
          >
            <X aria-hidden="true" size={14} />
          </button>
        ) : null}
      </div>

      <section
        aria-label="Core platform toolsets"
        className="flex flex-col gap-2"
      >
        <h2 className="text-[13px] font-semibold uppercase tracking-wide text-text-muted">
          Core platform toolsets
        </h2>
        {core.length === 0 ? (
          <p className="text-[13px] text-text-muted">
            No core toolsets match your filter.
          </p>
        ) : (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {core.map((toolset) => (
              <BuiltinCard
                key={String(toolset.id ?? "")}
                toolset={toolset}
                core
              />
            ))}
          </div>
        )}
      </section>

      {apiRoutes.length > 0 ? (
        <section
          aria-label="API route toolsets"
          className="flex flex-col gap-2"
        >
          <button
            type="button"
            aria-expanded={showApi}
            className="flex items-center gap-1.5 self-start text-text-muted hover:text-text"
            onClick={() => setApiOpen((v) => !v)}
          >
            {showApi ? (
              <ChevronDown aria-hidden="true" size={16} />
            ) : (
              <ChevronRight aria-hidden="true" size={16} />
            )}
            <span className="text-[13px] font-semibold uppercase tracking-wide">
              API route toolsets
            </span>
            <Badge tone="neutral">
              <span className="tabular-nums">{apiRoutes.length}</span>
            </Badge>
          </button>
          {showApi ? (
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
              {apiRoutes.map((toolset) => (
                <BuiltinCard key={String(toolset.id ?? "")} toolset={toolset} />
              ))}
            </div>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}

// ---- MCP OAuth panel ----------------------------------------------------

function McpOAuthPanel({ toolsetId }: { toolsetId: string }) {
  const queryClient = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const status = useQuery({
    queryKey: ["platform", "/toolsets", toolsetId, "oauth"],
    queryFn: ({ signal }) =>
      apiGet<AuthStatus>(
        `/toolsets/${encodeURIComponent(toolsetId)}/oauth/status`,
        { signal },
      ),
  });

  const connect = async () => {
    setError(null);
    setBusy(true);
    try {
      const answer = await apiPost<{ authorize_url?: string | null }>(
        `/toolsets/${encodeURIComponent(toolsetId)}/oauth/start`,
      );
      if (answer.authorize_url) {
        window.open(answer.authorize_url, "_blank", "noopener");
      }
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/toolsets", toolsetId, "oauth"],
      });
    } catch (err) {
      setError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  const disconnect = async () => {
    setError(null);
    setBusy(true);
    try {
      await apiPost(
        `/toolsets/${encodeURIComponent(toolsetId)}/oauth/disconnect`,
      );
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/toolsets", toolsetId, "oauth"],
      });
    } catch (err) {
      setError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  const state = status.data?.state;
  if (!status.data || state === "not_applicable") return null;

  return (
    <div
      className="flex flex-col gap-2 rounded-md border border-border-subtle bg-bg-1 p-3"
      data-testid="oauth-panel"
    >
      <div className="flex items-center gap-2">
        <span className="text-[13px] font-medium text-text">Sign in</span>
        <Badge
          tone={
            state === "connected"
              ? "success"
              : state === "error"
                ? "danger"
                : "warn"
          }
        >
          {state === "connected"
            ? "connected"
            : state === "needs_sign_in"
              ? "needs sign in"
              : state === "error"
                ? "error"
                : (state ?? "unknown")}
        </Badge>
      </div>
      {status.data?.reason ? (
        <p className="text-[13px] text-text-secondary">{status.data.reason}</p>
      ) : null}
      {error ? (
        <p role="alert" className="text-[13px] text-danger">
          {error}
        </p>
      ) : null}
      <div className="flex gap-2">
        {state === "connected" ? (
          <Button
            variant="secondary"
            size="sm"
            busy={busy}
            onClick={disconnect}
          >
            Disconnect
          </Button>
        ) : (
          <Button variant="primary" size="sm" busy={busy} onClick={connect}>
            Connect
          </Button>
        )}
      </div>
    </div>
  );
}

// ---- detail -------------------------------------------------------------

function ToolsetDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isNew = id === "new";
  const [tab, setTab] = useState("config");
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const existing = useEditRow<ToolsetRow>(
    "/toolsets",
    isNew ? null : id,
    (row) => toBody(toForm(row)),
  );

  const [provider, setProvider] = useState("mcp");
  const [transport, setTransport] = useState("stdio");
  const [command, setCommand] = useState("");
  const [url, setUrl] = useState("");
  const [envRows, setEnvRows] = useState<KeyValueRow[]>([]);
  const [headerRows, setHeaderRows] = useState<KeyValueRow[]>([]);
  const [source, setSource] = useState("");
  const [allowNetwork, setAllowNetwork] = useState(false);
  const [newProvider, setNewProvider] = useState("mcp");

  useEffect(() => {
    if (!existing.row) return;
    const form = toForm(existing.row);
    setProvider(form.provider);
    setTransport(form.transport);
    setCommand(form.command);
    setUrl(form.url);
    setEnvRows(form.envRows);
    setHeaderRows(form.headerRows);
    setSource(form.source);
    setAllowNetwork(form.allowNetwork);
  }, [existing.row]);

  const save = async () => {
    setServerError(null);
    setBusy(true);
    try {
      const body = toBody({
        provider: isNew ? newProvider : provider,
        transport,
        command,
        url,
        envRows,
        headerRows,
        source,
        allowNetwork,
      });
      if (isNew) {
        const created = await apiPost<ToolsetRow>("/toolsets", body);
        queryClient.invalidateQueries({ queryKey: ["platform", "/toolsets"] });
        navigate(
          `/platform/toolsets/${encodeURIComponent(String(created.id ?? ""))}`,
          { replace: true },
        );
      } else {
        await existing.save(body);
      }
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setBusy(true);
    try {
      await apiDelete(`/toolsets/${encodeURIComponent(id)}`);
      queryClient.invalidateQueries({ queryKey: ["platform", "/toolsets"] });
      navigate("/platform/toolsets", { replace: true });
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  if (!isNew && existing.isLoading) {
    return (
      <div className="flex flex-col gap-3">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  const isBuiltin = Boolean(existing.row?.builtin);
  const activeProvider = isNew ? newProvider : provider;

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <div className="flex items-center gap-3">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => navigate("/platform/toolsets")}
        >
          <ArrowLeft aria-hidden="true" size={15} />
          Toolsets
        </Button>
        <h1 className="text-[18px] font-semibold text-text">
          {isNew ? "New toolset" : existing.row?.label || id}
        </h1>
        {isBuiltin ? <Badge tone="neutral">built in</Badge> : null}
      </div>

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="config">Configuration</Tab>
          <Tab value="tools">Tools</Tab>
          {isNew ? null : <Tab value="sessions">Sessions</Tab>}
        </TabsList>

        <TabPanel value="config">
          {isBuiltin ? (
            <p className="text-[13px] text-text-secondary">
              This toolset is built in. Its configuration is managed by the
              platform.
            </p>
          ) : (
            <div className="flex max-w-[70ch] flex-col gap-4">
              {isNew ? (
                <FormField label="Provider" required>
                  <Select
                    options={[
                      { value: "mcp", label: "MCP" },
                      { value: "python", label: "Python" },
                      { value: "internal", label: "Internal" },
                    ]}
                    value={newProvider}
                    onValueChange={setNewProvider}
                    aria-label="Provider"
                  />
                </FormField>
              ) : (
                <p className="text-[13px] text-text-secondary">
                  Provider: <span className="text-text">{provider}</span>
                </p>
              )}

              {activeProvider === "mcp" ? (
                <>
                  <FormField label="Transport" required>
                    <Select
                      options={TRANSPORTS.map((t) => ({ value: t, label: t }))}
                      value={transport}
                      onValueChange={setTransport}
                      aria-label="Transport"
                    />
                  </FormField>
                  {transport === "stdio" ? (
                    <>
                      <FormField label="Command" help="One argument per line.">
                        <Textarea
                          rows={4}
                          value={command}
                          onChange={(e) => setCommand(e.target.value)}
                        />
                      </FormField>
                      <FormField label="Environment">
                        <KeyValueEditor
                          rows={envRows}
                          onChange={setEnvRows}
                          masked
                        />
                      </FormField>
                    </>
                  ) : (
                    <>
                      <FormField label="URL" required>
                        <Input
                          value={url}
                          onChange={(e) => setUrl(e.target.value)}
                        />
                      </FormField>
                      <FormField label="Headers">
                        <KeyValueEditor
                          rows={headerRows}
                          onChange={setHeaderRows}
                        />
                      </FormField>
                      {!isNew ? <McpOAuthPanel toolsetId={id} /> : null}
                    </>
                  )}
                </>
              ) : null}

              {activeProvider === "python" ? (
                <>
                  <FormField
                    label="Source"
                    help="Python module source for this toolset."
                  >
                    <Suspense fallback={<Skeleton className="h-40 w-full" />}>
                      <PythonSourceEditor value={source} onChange={setSource} />
                    </Suspense>
                  </FormField>
                  <PythonToolHelp />
                  <FormField label="Environment">
                    <KeyValueEditor
                      rows={envRows}
                      onChange={setEnvRows}
                      masked
                    />
                  </FormField>
                  <div className="flex items-center gap-2 text-[13px] text-text">
                    <Switch
                      checked={allowNetwork}
                      onCheckedChange={setAllowNetwork}
                      aria-label="Allow network"
                    />
                    <span aria-hidden="true">Allow network</span>
                  </div>
                </>
              ) : null}

              {activeProvider === "internal" ? (
                <p className="text-[13px] text-text-secondary">
                  Internal toolsets have no editable configuration.
                </p>
              ) : null}

              {serverError ? (
                <p role="alert" className="text-[13px] text-danger">
                  {serverError}
                </p>
              ) : null}
              <div className="flex gap-2">
                <Button variant="primary" busy={busy} onClick={save}>
                  {isNew ? "Create toolset" : "Save changes"}
                </Button>
                {isNew ? null : (
                  <Button variant="danger" busy={busy} onClick={remove}>
                    Delete
                  </Button>
                )}
              </div>
            </div>
          )}
        </TabPanel>

        <TabPanel value="tools">
          <ToolsetTools id={id} isNew={isNew} />
        </TabPanel>

        {isNew ? null : (
          <TabPanel value="sessions">
            <ToolsetSessions id={id} />
          </TabPanel>
        )}
      </Tabs>
    </div>
  );
}

// Lazy CodeMirror editor, loaded only when a Python toolset is open.
const PythonSourceEditor = lazy(() =>
  import("./PythonSourceEditor").then((m) => ({
    default: m.PythonSourceEditor,
  })),
);

// Convert a flat record (env, headers) into editable rows.
function rowsFromRecord(record: unknown): KeyValueRow[] {
  if (!record || typeof record !== "object") return [];
  return Object.entries(record as Record<string, unknown>).map(
    ([key, value]) => ({
      key,
      value: String(value),
    }),
  );
}

function recordFromRows(rows: KeyValueRow[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    if (row.key.trim()) out[row.key.trim()] = row.value;
  }
  return out;
}

function ToolsetTools({ id, isNew }: { id: string; isNew: boolean }) {
  const tools = useQuery({
    queryKey: ["platform", "/toolsets", id, "tools"],
    queryFn: ({ signal }) =>
      apiGet<{ tools: Array<{ id?: string; description?: string }> }>(
        `/toolsets/${encodeURIComponent(id)}/tools`,
        { signal },
      ),
    enabled: !isNew,
  });

  if (isNew) {
    return (
      <p className="text-[13px] text-text-muted">
        Create the toolset to see its tools.
      </p>
    );
  }
  if (tools.isLoading) {
    return (
      <div className="flex flex-col gap-2">
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-10 w-full" />
      </div>
    );
  }
  const items = tools.data?.tools ?? [];
  if (items.length === 0) {
    return (
      <p className="text-[13px] text-text-muted">
        This toolset exposes no tools.
      </p>
    );
  }
  return (
    <ul className="flex flex-col gap-1" aria-label="Tools">
      {items.map((tool) => (
        <li
          key={String(tool.id ?? "")}
          className="rounded-md border border-border-subtle bg-bg-1 px-3 py-2"
        >
          <span className="text-[14px] text-text">{tool.id}</span>
          {tool.description ? (
            <p className="text-[13px] text-text-secondary">
              {tool.description}
            </p>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

function ToolsetSessions({ id }: { id: string }) {
  const navigate = useNavigate();
  const sessions = useQuery({
    queryKey: ["platform", "/toolsets", id, "sessions"],
    queryFn: async ({ signal }) => {
      // Agents that expose a tool from this toolset...
      const agents = await apiPost<{ items: Array<{ id?: string | null }> }>(
        "/agents/find",
        {
          predicate: {
            kind: "predicate",
            left: { kind: "field", name: "tools" },
            op: "contains",
            right: { kind: "value", value: id },
          },
          page: { kind: "offset", offset: 0, length: 50 },
        },
        { signal },
      );
      const agentIds = (agents.items ?? [])
        .map((agent) => agent.id)
        .filter((agentId): agentId is string => Boolean(agentId));
      if (agentIds.length === 0) return { items: [] };
      // ...and the sessions bound to those agents.
      return apiPost<{
        items: Array<{
          id?: string | null;
          workspace_id?: string;
          name?: string | null;
          status?: string;
        }>;
      }>(
        "/sessions/find",
        {
          predicate: {
            kind: "predicate",
            left: { kind: "field", name: "binding.agent_id" },
            op: "in",
            right: { kind: "value", value: agentIds },
          },
          page: { kind: "offset", offset: 0, length: 50 },
          order_by: [{ field: "created_at", direction: "desc" }],
        },
        { signal },
      );
    },
  });

  if (sessions.isLoading) {
    return (
      <div className="flex flex-col gap-2">
        <Skeleton className="h-12 w-full" />
      </div>
    );
  }
  const items = sessions.data?.items ?? [];
  if (items.length === 0) {
    return (
      <p className="text-[13px] text-text-muted">
        No sessions run agents that use this toolset yet.
      </p>
    );
  }
  return (
    <ul className="flex flex-col gap-1" aria-label="Sessions">
      {items.map((session) => (
        <li key={String(session.id ?? "")}>
          <button
            type="button"
            className="flex w-full items-center gap-2 rounded-md border border-border-subtle bg-bg-1 px-3 py-2 text-left hover:bg-bg-hover"
            onClick={() =>
              navigate(
                `/studio/w/${encodeURIComponent(String(session.workspace_id ?? ""))}/s/${encodeURIComponent(String(session.id ?? ""))}`,
              )
            }
          >
            <span className="text-[14px] text-text">
              {session.name || session.id}
            </span>
            {session.status ? (
              <Badge tone="neutral">{session.status}</Badge>
            ) : null}
          </button>
        </li>
      ))}
    </ul>
  );
}

export function ToolsetsPage() {
  const location = useLocation();
  const id =
    location.pathname.replace(/^\/platform\/toolsets\/?/, "").split("/")[0] ??
    "";
  if (id) return <ToolsetDetail id={id} />;
  return <ToolsetList />;
}
