import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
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
  EntityListPage,
  FormSection,
  useBulkDelete,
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
  config?: { reasoning?: string | null } | null;
}

const REASONING_LEVELS = [
  "off",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
] as const;

const schema = z.object({
  id: z.string().optional(),
  description: z.string().min(1, "Description is required"),
  provider_id: z.string().min(1, "Pick a provider"),
  model_name: z.string().min(1, "Model name is required"),
  context_length: z.string().min(1, "Context window is required"),
  reasoning: z.string(),
});

type FormValues = z.infer<typeof schema>;

function ProfileForm({
  open,
  onOpenChange,
  row,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  row: Profile | null;
  onSubmit: (body: Record<string, unknown>) => Promise<void>;
}) {
  const form = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: {},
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
  const discovered = useQuery({
    queryKey: [
      "platform",
      "/llm_providers",
      selectedProvider ?? "",
      "discovered",
    ],
    queryFn: ({ signal }) =>
      apiGet<{ models: Array<{ name?: string }> }>(
        `/llm_providers/${encodeURIComponent(selectedProvider ?? "")}/discovered_models`,
        { signal },
      ),
    enabled: open && Boolean(selectedProvider),
  });

  useEffect(() => {
    if (!open) return;
    setServerError(null);
    if (row) {
      form.reset({
        id: row.id ?? "",
        description: row.description ?? "",
        provider_id: row.provider_id ?? "",
        model_name: row.model_name ?? "",
        context_length:
          row.context_length != null ? String(row.context_length) : "",
        reasoning: row.config?.reasoning ?? "off",
      });
    } else {
      form.reset({
        description: "",
        provider_id: "",
        model_name: "",
        context_length: "",
        reasoning: "off",
      });
    }
  }, [open, row, form]);

  const submit = form.handleSubmit(async (values) => {
    setServerError(null);
    setBusy(true);
    try {
      await onSubmit({
        ...(values.id?.trim() ? { id: values.id.trim() } : {}),
        description: values.description.trim(),
        provider_id: values.provider_id,
        model_name: values.model_name.trim(),
        context_length: Number(values.context_length),
        kind: "single",
        config:
          values.reasoning && values.reasoning !== "off"
            ? { reasoning: values.reasoning }
            : {},
      });
      onOpenChange(false);
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  });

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
            <Input placeholder="auto" {...form.register("id")} />
          </FormField>
          <FormField
            label="Description"
            required
            error={form.formState.errors.description?.message}
          >
            <Input {...form.register("description")} />
          </FormField>
        </FormSection>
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
                    className="rounded-full border border-border-control bg-bg-2 px-2 py-0.5 text-[12px] text-text-secondary hover:bg-bg-hover"
                    onClick={() =>
                      form.setValue("model_name", name, {
                        shouldValidate: true,
                      })
                    }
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
            <Input placeholder="gpt-4o-mini" {...form.register("model_name")} />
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
              options={REASONING_LEVELS.map((r) => ({ value: r, label: r }))}
              value={form.watch("reasoning")}
              onValueChange={(v) => form.setValue("reasoning", v)}
              aria-label="Reasoning"
            />
          </FormField>
        </FormSection>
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

  const saveMutation = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      editing
        ? apiPut(
            `/model_profiles/${encodeURIComponent(String(editing.id))}`,
            body,
          )
        : apiPost("/model_profiles", body),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: ["platform", "/model_profiles"],
      }),
  });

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
                {row.config?.reasoning ?? "off"}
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
      <ProfileForm
        open={formOpen}
        onOpenChange={setFormOpen}
        row={editing}
        onSubmit={async (body) => {
          await saveMutation.mutateAsync(body);
        }}
      />
      {dialog}
    </div>
  );
}
