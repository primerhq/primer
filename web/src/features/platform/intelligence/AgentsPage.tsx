import { useEffect, useMemo, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useLocation } from "react-router-dom";
import { apiDelete, apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import {
  Badge,
  Button,
  FormField,
  Input,
  Select,
  Skeleton,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
  Textarea,
} from "@/components/ui";
import { ArrowLeft, Check } from "lucide-react";
import { cn } from "@/lib/cn";
import { EntityListPage, useBulkDelete, useEntityPage } from "../shared";

// The agent create/edit form schema: description and a model profile are
// required; the rest is optional.
const agentSchema = z.object({
  description: z.string().min(1, "Description is required"),
  systemPrompt: z.string(),
  profileId: z.string().min(1, "Pick a model profile"),
  maxToolTurns: z.string(),
});

type AgentFormValues = z.infer<typeof agentSchema>;

interface Agent {
  id?: string | null;
  description?: string;
  model?: { profile_id?: string } | null;
  system_prompt?: string[] | null;
  tools?: string[] | null;
  max_tool_turns?: number | null;
  temperature?: number | null;
  max_output_tokens?: number | null;
  compaction_trigger_ratio?: number | null;
}

interface SessionRow {
  id?: string | null;
  workspace_id?: string;
  name?: string | null;
  status?: string;
}

// ---- list -----------------------------------------------------------------

function AgentList() {
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<Agent>({ path: "/agents", search, offset });
  const bulkDelete = useBulkDelete("/agents");

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <EntityListPage<Agent>
        title="Agents"
        noun="agents"
        singular="agent"
        total={page.data?.total ?? null}
        items={page.data?.items ?? []}
        getId={(row) => String(row.id ?? "")}
        loading={page.isLoading}
        error={page.error}
        onRetry={() => page.refetch()}
        onSearch={(q) => {
          setSearch(q);
          setOffset(0);
        }}
        onNew={() => navigate("/platform/agents/new")}
        onRowClick={(row) =>
          navigate(
            `/platform/agents/${encodeURIComponent(String(row.id ?? ""))}`,
          )
        }
        columns={[
          {
            key: "agent",
            header: "Agent",
            render: (row) => (
              <span className="flex flex-col gap-0.5">
                <span className="flex items-center gap-2">
                  <span className="text-[14px] font-medium text-text">
                    {row.id}
                  </span>
                  {row.id === "primer" ? (
                    <Badge tone="accent">default</Badge>
                  ) : null}
                </span>
                {row.description ? (
                  <span className="line-clamp-1 text-[13px] text-text-secondary">
                    {row.description}
                  </span>
                ) : null}
              </span>
            ),
          },
          {
            key: "profile",
            header: "Model Profile",
            render: (row) =>
              row.model?.profile_id ? (
                <span className="text-[13px] text-text-secondary">
                  {row.model.profile_id}
                </span>
              ) : (
                <span className="text-[13px] text-text-muted">
                  no model set
                </span>
              ),
          },
          {
            key: "tools",
            header: "Tools",
            hideOnMobile: true,
            render: (row) => (
              <span className="tabular-nums text-[13px] text-text-secondary">
                {row.tools?.length ?? 0}
              </span>
            ),
          },
        ]}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No agents yet"
        emptyGuidance="An agent pairs a model profile with a system prompt and tools."
      />
    </div>
  );
}

// ---- detail -------------------------------------------------------------

function AgentDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isNew = id === "new";
  const [tab, setTab] = useState("config");
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const existing = useQuery({
    queryKey: ["platform", "/agents", id],
    queryFn: ({ signal }) =>
      apiGet<Agent>(`/agents/${encodeURIComponent(id)}`, { signal }),
    enabled: !isNew,
  });

  // Form state via React Hook Form + Zod; the tools list is a composite
  // widget kept as local state.
  const form = useForm<AgentFormValues>({
    resolver: zodResolver(agentSchema),
    defaultValues: {
      description: "",
      systemPrompt: "",
      profileId: "",
      maxToolTurns: "",
    },
  });
  const [tools, setTools] = useState<string[]>([]);
  const [toolFilter, setToolFilter] = useState("");

  // Model profile choices.
  const profiles = useQuery({
    queryKey: ["platform", "/model_profiles", "choices"],
    queryFn: ({ signal }) =>
      apiGet<{
        items: Array<{ id?: string; name?: string; description?: string }>;
      }>("/model_profiles/choices?limit=200", { signal }),
  });

  // Tool catalogue for the checklist.
  const toolCatalogue = useQuery({
    queryKey: ["platform", "/tools"],
    queryFn: ({ signal }) =>
      apiGet<{
        items: Array<{
          id?: string;
          tools?: Array<{ scoped_id?: string; description?: string }>;
        }>;
      }>("/tools", { signal }),
  });

  // Sessions bound to this agent.
  const sessions = useQuery({
    queryKey: ["platform", "/agents", id, "sessions"],
    queryFn: ({ signal }) =>
      apiPost<{ items: SessionRow[] }>(
        "/sessions/find",
        {
          predicate: {
            kind: "predicate",
            left: { kind: "field", name: "binding.agent_id" },
            op: "=",
            right: { kind: "value", value: id },
          },
          page: { kind: "offset", offset: 0, length: 50 },
          order_by: [{ field: "created_at", direction: "desc" }],
        },
        { signal },
      ),
    enabled: !isNew,
  });

  // Populate the form once the row (or a new blank) is known.
  useEffect(() => {
    if (isNew) return;
    const row = existing.data;
    if (!row) return;
    form.reset({
      description: row.description ?? "",
      systemPrompt: (row.system_prompt ?? []).join("\n\n"),
      profileId: row.model?.profile_id ?? "",
      maxToolTurns:
        row.max_tool_turns != null ? String(row.max_tool_turns) : "",
    });
    setTools(row.tools ?? []);
  }, [isNew, existing.data, form]);

  const allTools = useMemo(() => {
    const out: Array<{
      scoped_id: string;
      description: string;
      toolset: string;
    }> = [];
    for (const entry of toolCatalogue.data?.items ?? []) {
      for (const tool of entry.tools ?? []) {
        if (tool.scoped_id) {
          out.push({
            scoped_id: tool.scoped_id,
            description: tool.description ?? "",
            toolset: String(entry.id ?? ""),
          });
        }
      }
    }
    return out;
  }, [toolCatalogue.data]);

  const visibleTools = allTools.filter((tool) =>
    tool.scoped_id.toLowerCase().includes(toolFilter.toLowerCase()),
  );

  const save = form.handleSubmit(async (values) => {
    setServerError(null);
    setBusy(true);
    try {
      const body: Record<string, unknown> = {
        description: values.description.trim(),
        model: { profile_id: values.profileId },
        system_prompt: values.systemPrompt.trim()
          ? [values.systemPrompt.trim()]
          : [],
        tools,
      };
      if (values.maxToolTurns.trim()) {
        body.max_tool_turns = Number(values.maxToolTurns);
      }
      if (isNew) {
        const created = await apiPost<Agent>("/agents", body);
        queryClient.invalidateQueries({ queryKey: ["platform", "/agents"] });
        navigate(
          `/platform/agents/${encodeURIComponent(String(created.id ?? ""))}`,
          { replace: true },
        );
      } else {
        await apiPut(`/agents/${encodeURIComponent(id)}`, body);
        queryClient.invalidateQueries({ queryKey: ["platform", "/agents"] });
        queryClient.invalidateQueries({
          queryKey: ["platform", "/agents", id],
        });
      }
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  });

  const remove = async () => {
    setBusy(true);
    try {
      await apiDelete(`/agents/${encodeURIComponent(id)}`);
      queryClient.invalidateQueries({ queryKey: ["platform", "/agents"] });
      navigate("/platform/agents", { replace: true });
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
        <Skeleton className="h-4 w-96" />
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <div className="flex items-center gap-3">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => navigate("/platform/agents")}
        >
          <ArrowLeft aria-hidden="true" size={15} />
          Agents
        </Button>
        <div className="flex min-w-0 flex-col">
          <h1 className="text-[18px] font-semibold text-text">
            {isNew ? "New agent" : id}
          </h1>
          {!isNew && existing.data?.description ? (
            <span className="line-clamp-1 text-[13px] text-text-secondary">
              {existing.data.description}
            </span>
          ) : null}
        </div>
      </div>

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="config">Configuration</Tab>
          {isNew ? null : <Tab value="sessions">Sessions</Tab>}
        </TabsList>

        <TabPanel value="config">
          <div className="flex max-w-[70ch] flex-col gap-4">
            <FormField
              label="Description"
              required
              error={form.formState.errors.description?.message}
            >
              <Input {...form.register("description")} />
            </FormField>
            <FormField
              label="System prompt"
              help="The agent's standing instructions."
            >
              <Textarea rows={6} {...form.register("systemPrompt")} />
            </FormField>
            <FormField
              label="Model profile"
              required
              error={form.formState.errors.profileId?.message}
            >
              <Select
                options={(profiles.data?.items ?? [])
                  .filter((p) => p.id)
                  .map((p) => ({
                    value: String(p.id),
                    label: p.name?.trim() || String(p.id),
                    description: p.description?.trim() || undefined,
                  }))}
                value={form.watch("profileId")}
                onValueChange={(v) =>
                  form.setValue("profileId", v, { shouldValidate: true })
                }
                placeholder="Select a profile"
                aria-label="Model profile"
              />
            </FormField>
            <FormField
              label="Max tool turns"
              help="Cap on tool-call rounds in one turn. Blank means unbounded."
            >
              <Input type="number" {...form.register("maxToolTurns")} />
            </FormField>
            <FormField
              label="Tools"
              help="Pick individual tools. Blank means the agent has no tools."
            >
              <div className="flex flex-col gap-2">
                <Input
                  type="search"
                  placeholder="Filter tools..."
                  aria-label="Filter tools"
                  value={toolFilter}
                  onChange={(e) => setToolFilter(e.target.value)}
                />
                <div
                  className="max-h-64 overflow-y-auto rounded-md border border-border-subtle bg-bg-1 p-2"
                  data-testid="tool-checklist"
                >
                  {visibleTools.length === 0 ? (
                    <p className="px-2 py-1 text-[13px] text-text-muted">
                      No tools match.
                    </p>
                  ) : (
                    visibleTools.map((tool) => {
                      const isChecked = tools.includes(tool.scoped_id);
                      return (
                        <button
                          key={tool.scoped_id}
                          type="button"
                          aria-pressed={isChecked}
                          aria-label={tool.scoped_id}
                          className="flex w-full cursor-pointer items-start gap-2 rounded-md px-2 py-1.5 text-left hover:bg-bg-hover"
                          onClick={() =>
                            setTools((prev) =>
                              prev.includes(tool.scoped_id)
                                ? prev.filter((t) => t !== tool.scoped_id)
                                : [...prev, tool.scoped_id],
                            )
                          }
                        >
                          <span
                            aria-hidden="true"
                            className={cn(
                              "mt-0.5 flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[5px] border",
                              isChecked
                                ? "border-accent bg-accent text-accent-fg"
                                : "border-border-control bg-bg-1",
                            )}
                          >
                            {isChecked ? (
                              <Check
                                aria-hidden="true"
                                size={13}
                                strokeWidth={3}
                              />
                            ) : null}
                          </span>
                          <span className="flex flex-col">
                            <span className="text-[13px] text-text">
                              {tool.scoped_id}
                            </span>
                            {tool.description ? (
                              <span className="text-[12px] text-text-muted">
                                {tool.description}
                              </span>
                            ) : null}
                          </span>
                        </button>
                      );
                    })
                  )}
                </div>
              </div>
            </FormField>
            {serverError ? (
              <p role="alert" className="text-[13px] text-danger">
                {serverError}
              </p>
            ) : null}
            <div className="flex gap-2">
              <Button variant="primary" busy={busy} onClick={save}>
                {isNew ? "Create agent" : "Save changes"}
              </Button>
              {isNew ? null : (
                <Button variant="danger" busy={busy} onClick={remove}>
                  Delete
                </Button>
              )}
            </div>
          </div>
        </TabPanel>

        {isNew ? null : (
          <TabPanel value="sessions">
            <SessionList
              loading={sessions.isLoading}
              items={sessions.data?.items ?? []}
              error={sessions.error}
            />
          </TabPanel>
        )}
      </Tabs>
    </div>
  );
}

function SessionList({
  loading,
  items,
  error,
}: {
  loading: boolean;
  items: SessionRow[];
  error: unknown;
}) {
  const navigate = useNavigate();
  if (loading) {
    return (
      <div className="flex flex-col gap-2">
        <Skeleton className="h-12 w-full" />
        <Skeleton className="h-12 w-full" />
      </div>
    );
  }
  if (error) {
    return <p className="text-[13px] text-danger">Could not load sessions.</p>;
  }
  if (items.length === 0) {
    return (
      <p className="text-[13px] text-text-muted">
        No sessions are bound to this agent yet.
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

export function AgentsPage() {
  const location = useLocation();
  // The shell mounts this at /platform/agents/*; read the id from the path.
  const id =
    location.pathname.replace(/^\/platform\/agents\/?/, "").split("/")[0] ?? "";
  if (id) return <AgentDetail id={id} />;
  return <AgentList />;
}
