import { useEffect, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import {
  Button,
  DropdownMenu,
  DropdownMenuItem,
  FormField,
  Input,
  Select,
  Sheet,
} from "@/components/ui";
import { MoreVertical } from "lucide-react";
import {
  MODEL_DEFAULT,
  MODEL_DEFAULT_LABEL,
  REASONING_OPTIONS,
  storedReasoning,
} from "@/lib/reasoning";
import {
  EntityListPage,
  FormSection,
  useBulkDelete,
  useEditRow,
  useEntityDelete,
  useEntityPage,
} from "../shared";

// LLM model profiles (GET /v1/model_profiles). A profile names one provider
// + model and the context window; reasoning is the only API-level tunable.
interface Profile {
  id?: string | null;
  description?: string;
  provider_id?: string | null;
  model_name?: string | null;
  context_length?: number | null;
  kind?: string;
  // Named by a combined ("aggregated") profile only.
  members?: string[] | null;
  strategy?: string;
  failover_point?: string;
  failover_on?: string;
  config?: { reasoning?: string | { custom: string } | null } | null;
}

const schema = z.object({
  id: z.string().optional(),
  description: z.string().min(1, "Description is required"),
  provider_id: z.string().min(1, "Pick a provider"),
  model_name: z.string().min(1, "Model name is required"),
  context_length: z.string().min(1, "Context window is required"),
  reasoning: z.string(),
});

// A combined profile names members, not a provider and a model.
const combinedSchema = schema.extend({
  provider_id: z.string(),
  model_name: z.string(),
  context_length: z.string(),
});

type FormValues = z.infer<typeof schema>;

const BLANK: FormValues = {
  id: "",
  description: "",
  provider_id: "",
  model_name: "",
  context_length: "",
  reasoning: MODEL_DEFAULT,
};

// A hand-written reasoning value has no level to pick: the form names it and
// leaves it as stored.
const CUSTOM = "custom";

function toForm(row: Profile): FormValues {
  const reasoning = row.config?.reasoning;
  return {
    id: row.id ?? "",
    description: row.description ?? "",
    provider_id: row.provider_id ?? "",
    model_name: row.model_name ?? "",
    context_length:
      row.context_length != null ? String(row.context_length) : "",
    reasoning:
      typeof reasoning === "object" && reasoning
        ? CUSTOM
        : (reasoning ?? MODEL_DEFAULT),
  };
}

function toBody(form: FormValues, combined: boolean) {
  const description = form.description.trim();
  if (combined) return { description, kind: "aggregated" };
  return {
    description,
    provider_id: form.provider_id,
    model_name: form.model_name.trim(),
    context_length: Number(form.context_length),
    kind: "single",
    config:
      form.reasoning === CUSTOM
        ? {}
        : { reasoning: storedReasoning(form.reasoning) },
  };
}

function reasoningLabel(row: Profile): string {
  // A combined profile has none of its own: each member carries its settings.
  if (row.kind === "aggregated") return "-";
  const reasoning = row.config?.reasoning;
  return typeof reasoning === "object" && reasoning
    ? `custom: ${reasoning.custom}`
    : (reasoning ?? MODEL_DEFAULT_LABEL);
}

function ProfileForm({
  open,
  onOpenChange,
  row,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  row: Profile | null;
}) {
  const queryClient = useQueryClient();
  const combined = row?.kind === "aggregated";
  const existing = useEditRow<Profile>(
    "/model_profiles",
    open && row?.id ? row.id : null,
    (stored) => toBody(toForm(stored), stored.kind === "aggregated"),
  );
  const form = useForm<FormValues>({
    resolver: zodResolver(combined ? combinedSchema : schema),
    defaultValues: BLANK,
  });
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Providers for the selector.
  const providers = useQuery({
    queryKey: ["platform", "/llm_providers", "options"],
    queryFn: ({ signal }) =>
      apiGet<{ items: Array<{ id?: string | null }> }>(
        "/llm_providers?limit=200",
        { signal },
      ),
    enabled: open,
  });
  // Discovered models for the selected provider, with manual-entry fallback.
  const selectedProvider = form.watch("provider_id");
  // Keyed outside ["platform", "/llm_providers"]: the probe stamps the row, and the
  // llm_provider.updated that announces would ask the upstream again, without end.
  const discovered = useQuery({
    queryKey: ["discovered-models", selectedProvider ?? ""],
    queryFn: ({ signal }) =>
      apiGet<{
        models: Array<{
          name?: string;
          display_name?: string | null;
          context_length?: number | null;
        }>;
      }>(
        `/llm_providers/${encodeURIComponent(selectedProvider ?? "")}/discovered_models`,
        { signal },
      ),
    enabled: open && Boolean(selectedProvider),
  });

  // The window the last click on a model filled in.
  const clickedWindow = useRef<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setServerError(null);
    clickedWindow.current = null;
    // Blank while the stored row loads, never the last one's values.
    form.reset(row && existing.row ? toForm(existing.row) : BLANK);
  }, [open, row, existing.row, form]);

  const pickModel = (name: string, contextLength?: number | null) => {
    form.setValue("model_name", name, { shouldValidate: true });
    if (contextLength) {
      clickedWindow.current = String(contextLength);
      form.setValue("context_length", clickedWindow.current, {
        shouldValidate: true,
      });
    } else if (form.getValues("context_length") === clickedWindow.current) {
      // That number is the last model's, not this one's.
      clickedWindow.current = null;
      form.setValue("context_length", "");
    }
  };

  const submit = form.handleSubmit(async (values) => {
    setServerError(null);
    setBusy(true);
    try {
      const body = toBody(values, combined);
      if (row) {
        await existing.save(body);
      } else {
        const id = values.id?.trim();
        await apiPost("/model_profiles", id ? { id, ...body } : body);
        await queryClient.invalidateQueries({
          queryKey: ["platform", "/model_profiles"],
        });
      }
      onOpenChange(false);
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  });

  const stored = existing.row?.config?.reasoning;
  const reasoningOptions = [
    ...REASONING_OPTIONS,
    ...(typeof stored === "object" && stored
      ? [{ value: CUSTOM, label: `custom: ${stored.custom}` }]
      : []),
  ];

  return (
    <Sheet
      open={open}
      onOpenChange={onOpenChange}
      title={row ? "Edit profile" : "New profile"}
      footer={
        <div className="flex justify-end gap-2">
          <Button
            variant="ghost"
            onClick={() => onOpenChange(false)}
            aria-disabled={busy ? true : undefined}
          >
            Cancel
          </Button>
          <Button
            type="submit"
            form="profile-form"
            variant="primary"
            busy={busy}
          >
            {row ? "Save changes" : "Create profile"}
          </Button>
        </div>
      }
    >
      <form
        id="profile-form"
        onSubmit={submit}
        className="flex flex-col gap-4"
        noValidate
      >
        <FormSection title="Identity">
          <FormField
            label="ID"
            help="Optional. The server assigns one when left blank."
          >
            <Input
              placeholder="auto"
              readOnly={row !== null}
              {...form.register("id")}
            />
          </FormField>
          <FormField
            label="Description"
            required
            error={form.formState.errors.description?.message}
          >
            <Input {...form.register("description")} />
          </FormField>
        </FormSection>
        {combined ? (
          <FormSection
            title="Members"
            description="This profile fails over across other profiles, in this order."
          >
            <p className="text-[13px] text-text">
              {existing.row?.members?.join(", ")}
            </p>
            <p className="text-[12px] text-text-muted">
              Strategy {existing.row?.strategy}, failover{" "}
              {existing.row?.failover_point} on {existing.row?.failover_on}.
              Change the members and these settings through the API.
            </p>
          </FormSection>
        ) : (
          <FormSection
            title="Model"
            description="The provider and model this profile names."
          >
            <FormField
              label="Provider"
              required
              error={form.formState.errors.provider_id?.message}
            >
              <Select
                options={(providers.data?.items ?? [])
                  .filter((p) => p.id)
                  .map((p) => ({ value: String(p.id), label: String(p.id) }))}
                value={selectedProvider}
                onValueChange={(v) =>
                  form.setValue("provider_id", v, { shouldValidate: true })
                }
                placeholder="Select a provider"
                aria-label="Provider"
              />
            </FormField>
            {discovered.error ? (
              <p role="alert" className="text-[13px] text-danger">
                {readRefusal(discovered.error).message}
              </p>
            ) : null}
            {discovered.data?.models?.length ? (
              <div
                className="flex flex-wrap gap-1"
                data-testid="discovered-profile-models"
              >
                {discovered.data.models.map((m) => {
                  const name = m.name;
                  if (!name) return null;
                  return (
                    <button
                      key={name}
                      type="button"
                      // An alias such as "opus" does not say which version.
                      title={
                        m.display_name && m.display_name !== name
                          ? m.display_name
                          : undefined
                      }
                      className="rounded-full border border-border-control bg-bg-2 px-2 py-0.5 text-[12px] text-text-secondary hover:bg-bg-hover"
                      onClick={() => pickModel(name, m.context_length)}
                    >
                      {name}
                    </button>
                  );
                })}
              </div>
            ) : null}
            <FormField
              label="Model"
              required
              error={form.formState.errors.model_name?.message}
            >
              <Input
                placeholder="gpt-4o-mini"
                {...form.register("model_name")}
              />
            </FormField>
            <FormField
              label="Context window"
              required
              help="Maximum tokens the model accepts in a request."
              error={form.formState.errors.context_length?.message}
            >
              <Input type="number" {...form.register("context_length")} />
            </FormField>
            <FormField
              label="Reasoning"
              help="Reasoning effort for this profile."
            >
              <Select
                options={reasoningOptions}
                value={form.watch("reasoning")}
                onValueChange={(v) => form.setValue("reasoning", v)}
                aria-label="Reasoning"
              />
            </FormField>
          </FormSection>
        )}
        {existing.error ? (
          <p role="alert" className="text-[13px] text-danger">
            {readRefusal(existing.error).message}
          </p>
        ) : null}
        {serverError ? (
          <p role="alert" className="text-[13px] text-danger">
            {serverError}
          </p>
        ) : null}
      </form>
    </Sheet>
  );
}

export function ProfilesPage() {
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<Profile | null>(null);
  const queryClient = useQueryClient();
  const page = useEntityPage<Profile>({
    path: "/model_profiles",
    search,
    offset,
  });
  const { requestDelete, dialog } = useEntityDelete("/model_profiles");
  const bulkDelete = useBulkDelete("/model_profiles");

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <EntityListPage<Profile>
        title="LLM Profiles"
        noun="profiles"
        singular="profile"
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
        onNew={() => {
          setEditing(null);
          setFormOpen(true);
        }}
        columns={[
          {
            key: "profile",
            header: "Profile",
            render: (row) => (
              <span className="flex flex-col gap-0.5">
                <span className="text-[14px] font-medium text-text">
                  {row.id}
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
            key: "provider-model",
            header: "Provider / Model",
            render: (row) => (
              <span className="text-[13px] text-text-secondary">
                {row.provider_id ?? "?"} · {row.model_name ?? "?"}
              </span>
            ),
          },
          {
            key: "context",
            header: "Context",
            align: "right",
            hideOnMobile: true,
            render: (row) =>
              row.context_length != null ? (
                <span className="tabular-nums text-[13px] text-text-secondary">
                  {row.context_length.toLocaleString()}
                </span>
              ) : (
                <span className="text-[13px] text-text-muted">-</span>
              ),
          },
          {
            key: "reasoning",
            header: "Reasoning",
            hideOnMobile: true,
            render: (row) => (
              <span className="text-[13px] text-text-muted">
                {reasoningLabel(row)}
              </span>
            ),
          },
        ]}
        rowActions={(row) => (
          <DropdownMenu
            trigger={
              <button
                type="button"
                aria-label={`Actions for ${row.id ?? ""}`}
                className="rounded-md p-1.5 text-text-muted hover:bg-bg-hover hover:text-text"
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
            <DropdownMenuItem
              onSelect={async () => {
                const { id: _id, ...rest } = row;
                await apiPost("/model_profiles", {
                  ...rest,
                  description: `${row.description ?? row.id ?? ""} (copy)`,
                });
                queryClient.invalidateQueries({
                  queryKey: ["platform", "/model_profiles"],
                });
              }}
            >
              Duplicate
            </DropdownMenuItem>
            <DropdownMenuItem
              danger
              onSelect={() => requestDelete(String(row.id ?? ""))}
            >
              Delete
            </DropdownMenuItem>
          </DropdownMenu>
        )}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No profiles yet"
        emptyGuidance="A profile pairs a provider with a model so agents and sessions can name it."
      />
      <ProfileForm open={formOpen} onOpenChange={setFormOpen} row={editing} />
      {dialog}
    </div>
  );
}
