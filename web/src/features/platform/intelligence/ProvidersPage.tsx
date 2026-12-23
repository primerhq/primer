import { useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { apiPost, apiPut } from "@/api/client";
import { Badge, TabPanel, Tabs, TabsList, Tab } from "@/components/ui";
import { Button, DropdownMenu, DropdownMenuItem } from "@/components/ui";
import { MoreVertical, Pencil } from "lucide-react";
import {
  EntityListPage,
  useBulkDelete,
  useEntityDelete,
  useEntityPage,
} from "../shared";
import { ProviderForm, type ProviderFormSpec } from "./ProviderForm";
import { JoinDialog, MachineSheet } from "./RemoteMachine";
import { ActiveArtifactStoreBar, ActiveSpeechBar } from "./ActiveConfigBars";
import { notifyError, notifySuccess } from "@/lib/notify";

// The 12 provider backends, each with its verified base path. Agent runtimes
// live under /llm_providers (filtered by kind); semantic search is /ssp.
// There is no /agent_runtimes or /semantic_search_providers route.
interface TabSpec {
  key: string;
  label: string;
  spec: ProviderFormSpec;
  /** Client-side kind filter for tabs that share /llm_providers. */
  kindFilter?: { include?: string[]; exclude?: string[] };
  /** Row ids the server seeds and protects: no delete offered. */
  builtinIds: string[];
  /** The tab serves GET {basePath}/_types field metadata. */
  hasTypesEndpoint?: boolean;
  /** The tab serves POST {basePath}/_test draft connection probes. */
  supportsTest?: boolean;
  /** The tab serves POST {basePath}/{id}/invalidate cache invalidation. */
  supportsInvalidate?: boolean;
}

const TABS: TabSpec[] = [
  {
    key: "llm",
    label: "LLM",
    builtinIds: [],
    kindFilter: { exclude: ["claude_code", "codex", "antigravity"] },
    spec: {
      basePath: "/llm_providers",
      kindField: "provider",
      kinds: [
        "openresponses",
        "openchat",
        "gemini",
        "anthropic",
        "ollama",
        "openrouter",
      ],
      hasLimits: true,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: true,
      hasTypesEndpoint: true,
      supportsTest: false,
    },
    hasTypesEndpoint: true,
    supportsTest: false,
    supportsInvalidate: true,
  },
  {
    key: "agent_runtime",
    label: "Agent Runtimes",
    builtinIds: [],
    kindFilter: { include: ["claude_code", "codex", "antigravity"] },
    spec: {
      basePath: "/llm_providers",
      kindField: "provider",
      kinds: ["claude_code", "codex", "antigravity"],
      hasLimits: true,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: false,
    },
    hasTypesEndpoint: true,
    supportsTest: false,
    supportsInvalidate: true,
  },
  {
    key: "embedding",
    label: "Embedding",
    builtinIds: ["huggingface"],
    spec: {
      basePath: "/embedding_providers",
      kindField: "provider",
      kinds: ["huggingface", "openai", "gemini"],
      hasLimits: true,
      hasModels: true,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: true,
  },
  {
    key: "ssp",
    label: "Semantic Search",
    builtinIds: ["lance", "pgvector"],
    spec: {
      basePath: "/ssp",
      kindField: "provider",
      kinds: ["pgvector", "pgvectorscale", "lance"],
      hasLimits: false,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: true,
  },
  {
    key: "cross_encoder",
    label: "Cross Encoder",
    builtinIds: ["huggingface-ce"],
    spec: {
      basePath: "/cross_encoder_providers",
      kindField: "provider",
      kinds: ["huggingface"],
      hasLimits: true,
      hasModels: true,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: true,
  },
  {
    key: "workspace",
    label: "Workspace",
    builtinIds: ["local"],
    spec: {
      basePath: "/workspace_providers",
      kindField: "provider",
      kinds: ["local", "container", "kubernetes", "remote"],
      hasLimits: false,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: false,
      supportsTest: false,
    },
    hasTypesEndpoint: false,
    supportsTest: false,
    supportsInvalidate: false,
  },
  {
    key: "web_search",
    label: "Web Search",
    builtinIds: ["DuckDuckGo"],
    spec: {
      basePath: "/web_search_providers",
      kindField: "provider_type",
      kinds: ["duckduckgo", "tavily", "firecrawl", "exa"],
      hasLimits: false,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: false,
  },
  {
    key: "web_fetch",
    label: "Web Fetch",
    // The server seeds and protects "local" (the in-process httpx fetch);
    // "httpx" is the spec's name for that built-in and stays protected too.
    builtinIds: ["httpx", "local"],
    spec: {
      basePath: "/web_fetch_providers",
      kindField: "provider_type",
      kinds: ["local", "jina", "firecrawl", "exa"],
      hasLimits: false,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
      fallbackKinds: ["httpx", "firecrawl", "jina"],
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: false,
  },
  {
    key: "channel",
    label: "Channels",
    builtinIds: [],
    spec: {
      basePath: "/channel_providers",
      kindField: "provider",
      kinds: ["slack", "telegram", "discord"],
      hasLimits: false,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: false,
      supportsTest: false,
    },
    hasTypesEndpoint: false,
    supportsTest: false,
    supportsInvalidate: false,
  },
  {
    key: "artifact_storage",
    label: "Artifact Storage",
    builtinIds: ["artifact-storage-default"],
    spec: {
      basePath: "/artifact_storage_providers",
      kindField: "provider",
      kinds: ["db", "filesystem", "s3"],
      hasLimits: false,
      hasModels: false,
      hasSpeechDefaults: false,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: false,
  },
  {
    key: "tts",
    label: "TTS",
    builtinIds: [],
    spec: {
      basePath: "/tts_providers",
      kindField: "provider",
      kinds: ["openai"],
      hasLimits: true,
      hasModels: false,
      hasSpeechDefaults: true,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: false,
  },
  {
    key: "stt",
    label: "ASR",
    builtinIds: [],
    spec: {
      basePath: "/stt_providers",
      kindField: "provider",
      kinds: ["openai"],
      hasLimits: true,
      hasModels: false,
      hasSpeechDefaults: true,
      supportsDiscover: false,
      hasTypesEndpoint: true,
      supportsTest: true,
    },
    hasTypesEndpoint: true,
    supportsTest: true,
    supportsInvalidate: false,
  },
];

type Row = Record<string, unknown> & { id?: string | null };

export function ProvidersPage() {
  const navigate = useNavigate();
  // A machine's page has its own address, under the Workspace tab.
  const machineId =
    /\/platform\/providers\/machines\/([^/]+)/.exec(
      useLocation().pathname,
    )?.[1] ?? null;
  const [activeKey, setActiveKey] = useState(
    machineId != null ? "workspace" : "llm",
  );
  // The provider whose join dialog is open.
  const [joining, setJoining] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<Row | null>(null);
  const queryClient = useQueryClient();

  const tab = TABS.find((t) => t.key === activeKey) ?? (TABS[0] as TabSpec);
  const page = useEntityPage<Row>({ path: tab.spec.basePath, search, offset });

  // Client-side kind filter for the two tabs that share /llm_providers.
  const items = (page.data?.items ?? []).filter((row) => {
    const kind = String(row[tab.spec.kindField] ?? "");
    if (tab.kindFilter?.include) return tab.kindFilter.include.includes(kind);
    if (tab.kindFilter?.exclude) return !tab.kindFilter.exclude.includes(kind);
    return true;
  });

  const switchTab = (key: string) => {
    setActiveKey(key);
    setSearch("");
    setOffset(0);
  };

  const saveMutation = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      editing
        ? apiPut(
            `${tab.spec.basePath}/${encodeURIComponent(String(editing.id))}`,
            body,
          )
        : apiPost(tab.spec.basePath, body),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: ["platform", tab.spec.basePath],
      }),
  });

  const { requestDelete, dialog } = useEntityDelete(tab.spec.basePath);
  const bulkDelete = useBulkDelete(tab.spec.basePath);

  // Cache invalidation: drops the cached adapter so the next call rebuilds
  // it from the stored row (the row-menu "Invalidate cache" item).
  const invalidateMutation = useMutation({
    mutationFn: (id: string) =>
      apiPost(`${tab.spec.basePath}/${encodeURIComponent(id)}/invalidate`, {}),
    onSuccess: () => {
      notifySuccess("Provider cache invalidated");
      queryClient.invalidateQueries({
        queryKey: ["platform", tab.spec.basePath],
      });
    },
    onError: (err: unknown) => {
      notifyError(err, "Could not invalidate the provider cache");
    },
  });

  const isBuiltin = (row: Row) =>
    row.id != null && tab.builtinIds.includes(String(row.id));
  const isMachine = (row: Row) => row.provider === "remote";
  const openMachine = (row: Row) =>
    navigate(
      `/platform/providers/machines/${encodeURIComponent(String(row.id))}`,
    );

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Tabs
        value={activeKey}
        onValueChange={switchTab}
        className="min-h-0 flex-1"
      >
        <TabsList className="max-w-full flex-nowrap overflow-x-auto">
          {TABS.map((t) => (
            <Tab key={t.key} value={t.key}>
              {t.label}
            </Tab>
          ))}
        </TabsList>
        {/* The list panel is a real TabPanel: every tab's aria-controls
            must reference an element that exists (axe: aria-valid-attr-
            value), and the panel keeps the list inside the tablist's
            controlled region. */}
        <TabPanel value={activeKey} className="flex min-h-0 flex-1 flex-col">
          <EntityListPage<Row>
            title={tab.label}
            noun={tab.label.toLowerCase()}
            singular={tab.label.toLowerCase()}
            total={items.length}
            items={items}
            getId={(row) => String(row.id ?? "")}
            loading={page.isLoading}
            error={page.error}
            onRetry={() => page.refetch()}
            onSearch={(q) => {
              setSearch(q);
              setOffset(0);
            }}
            onNew={() => {
              setEditing(null);
              setFormOpen(true);
            }}
            newLabel={`New ${tab.label.toLowerCase()}`}
            onRowClick={(row) => {
              if (isBuiltin(row)) return;
              if (isMachine(row)) {
                openMachine(row);
                return;
              }
              setEditing(row);
              setFormOpen(true);
            }}
            columns={[
              {
                key: "provider",
                header: "Provider",
                render: (row) => (
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[14px] font-medium text-text">
                      {String(row.id ?? "")}
                    </span>
                    {typeof row.description === "string" &&
                    row.description !== "" ? (
                      <span className="font-mono text-[12px] text-text-muted">
                        {row.description}
                      </span>
                    ) : null}
                  </div>
                ),
              },
              {
                key: "backend",
                header: "Backend",
                width: "120px",
                render: (row) => (
                  <Badge tone="neutral">
                    {String(row[tab.spec.kindField] ?? "")}
                  </Badge>
                ),
              },
              {
                key: "details",
                header: "Endpoint / Details",
                render: (row) => {
                  const config = (row.config ?? {}) as Record<string, unknown>;
                  const url =
                    typeof config.url === "string" ? config.url : null;
                  const models = Array.isArray(row.models) ? row.models : [];
                  if (isMachine(row)) {
                    return (
                      <span className="text-[12px] text-text-muted">
                        {String(config.machine_name ?? "")}
                      </span>
                    );
                  }
                  if (url != null) {
                    return (
                      <span className="font-mono text-[12px] text-text-muted">
                        {url}
                      </span>
                    );
                  }
                  if (models.length > 0) {
                    return (
                      <span className="text-[12px] text-text-muted">
                        <span className="tabular-nums">{models.length}</span>{" "}
                        model{models.length === 1 ? "" : "s"}
                      </span>
                    );
                  }
                  return <span className="text-[12px] text-text-muted">-</span>;
                },
              },
            ]}
            rowActions={(row) =>
              isBuiltin(row) ? (
                <Badge tone="neutral">built in</Badge>
              ) : (
                <div className="flex items-center gap-1">
                  {isMachine(row) ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={`Open machine ${String(row.id ?? "")}`}
                      onClick={() => openMachine(row)}
                    >
                      Machine
                    </Button>
                  ) : null}
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label={`Edit ${String(row.id ?? "")}`}
                    onClick={() => {
                      setEditing(row);
                      setFormOpen(true);
                    }}
                  >
                    <Pencil aria-hidden="true" size={14} />
                    Edit
                  </Button>
                  <DropdownMenu
                    trigger={
                      <button
                        type="button"
                        aria-label={`Actions for ${String(row.id ?? "")}`}
                        className="flex items-center justify-center rounded-md p-1.5 text-text-muted hover:bg-bg-hover hover:text-text max-sm:min-h-[44px] max-sm:min-w-[44px]"
                      >
                        <MoreVertical aria-hidden="true" size={16} />
                      </button>
                    }
                  >
                    <DropdownMenuItem
                      onSelect={() => {
                        setEditing(row);
                        setFormOpen(true);
                      }}
                    >
                      Edit
                    </DropdownMenuItem>
                    {tab.supportsInvalidate === true ? (
                      <DropdownMenuItem
                        onSelect={() =>
                          invalidateMutation.mutate(String(row.id ?? ""))
                        }
                      >
                        Invalidate cache
                      </DropdownMenuItem>
                    ) : null}
                    <DropdownMenuItem
                      danger
                      onSelect={() => requestDelete(String(row.id ?? ""))}
                    >
                      Delete
                    </DropdownMenuItem>
                  </DropdownMenu>
                </div>
              )
            }
            isSelectable={(row) => !isBuiltin(row)}
            onDeleteSelected={bulkDelete}
            offset={offset}
            limit={50}
            onPageChange={setOffset}
            emptyHeading={`No ${tab.label.toLowerCase()} yet`}
            emptyGuidance="Register a provider backend so agents and sessions can use it."
            topSlot={
              tab.key === "tts" || tab.key === "stt" ? (
                <ActiveSpeechBar
                  mode={tab.key === "tts" ? "tts" : "stt"}
                  providers={items}
                />
              ) : tab.key === "artifact_storage" ? (
                <ActiveArtifactStoreBar providers={items} />
              ) : null
            }
          />
        </TabPanel>
      </Tabs>

      <ProviderForm
        open={formOpen}
        onOpenChange={setFormOpen}
        spec={tab.spec}
        row={editing}
        onSubmit={async (body) => {
          const saved = (await saveMutation.mutateAsync(body)) as Row;
          // A new machine is no use until it joins: show how, at once.
          if (editing == null && saved.provider === "remote") {
            setJoining(String(saved.id));
          }
        }}
      />
      {machineId != null ? (
        <MachineSheet
          key={`machine:${machineId}`}
          providerId={decodeURIComponent(machineId)}
          onClose={() => navigate("/platform/providers")}
          onJoinToken={() => setJoining(decodeURIComponent(machineId))}
        />
      ) : null}
      {joining != null ? (
        <JoinDialog
          key={`join:${joining}`}
          providerId={joining}
          onClose={() => setJoining(null)}
        />
      ) : null}
      {dialog}
    </div>
  );
}
