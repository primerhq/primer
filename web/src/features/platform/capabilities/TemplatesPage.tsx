import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import {
  Badge,
  Banner,
  Button,
  DropdownMenu,
  DropdownMenuItem,
  FormField,
  Input,
  Select,
  Sheet,
  Switch,
  Textarea,
} from "@/components/ui";
import { MoreVertical } from "lucide-react";
import {
  EntityListPage,
  KeyValueEditor,
  useBulkDelete,
  useEntityDelete,
  useEntityPage,
} from "../shared";
import type { KeyValueRow } from "../shared";

// The template primer ships and protects: the server refuses edits/deletes.
const RESERVED_IDS = ["local-default"];

interface WorkspaceTemplate {
  id?: string | null;
  description?: string;
  provider_id?: string;
  backend?: { kind?: string; image?: string; privileged?: boolean } | null;
  env?: Record<string, string> | null;
  init_commands?: string[] | null;
}

interface WorkspaceProvider {
  id?: string | null;
  provider?: string;
}

function isReserved(row: WorkspaceTemplate) {
  return row.id != null && RESERVED_IDS.includes(String(row.id));
}

// ---- list -----------------------------------------------------------------

function TemplateList() {
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<WorkspaceTemplate | null>(null);
  const queryClient = useQueryClient();
  const page = useEntityPage<WorkspaceTemplate>({
    path: "/workspace_templates",
    search,
    offset,
  });
  const { requestDelete, dialog } = useEntityDelete("/workspace_templates");
  const bulkDelete = useBulkDelete("/workspace_templates");

  const duplicate = useMutation({
    mutationFn: async (row: WorkspaceTemplate) => {
      const { id: _id, ...rest } = row;
      await apiPost("/workspace_templates", {
        ...rest,
        description: `${row.description ?? row.id ?? ""} (copy)`,
      });
    },
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: ["platform", "/workspace_templates"],
      }),
  });

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <EntityListPage<WorkspaceTemplate>
        title="Workspace Templates"
        noun="templates"
        singular="template"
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
            key: "template",
            header: "Template",
            render: (row) => (
              <span className="flex flex-col gap-0.5">
                <span className="flex items-center gap-2">
                  <span className="text-[14px] font-medium text-text">
                    {row.id}
                  </span>
                  {isReserved(row) ? (
                    <Badge tone="neutral">read-only</Badge>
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
            key: "provider",
            header: "Provider",
            render: (row) => (
              <span className="text-[13px] text-text-secondary">
                {row.provider_id ?? "?"}
              </span>
            ),
          },
          {
            key: "backend",
            header: "Backend",
            hideOnMobile: true,
            render: (row) =>
              row.backend?.kind ? (
                <Badge tone="neutral">{row.backend.kind}</Badge>
              ) : (
                <span className="text-[13px] text-text-muted">-</span>
              ),
          },
        ]}
        onRowClick={(row) => {
          if (isReserved(row)) return;
          setEditing(row);
          setFormOpen(true);
        }}
        rowActions={(row) =>
          isReserved(row) ? (
            <Badge tone="neutral">built in</Badge>
          ) : (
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
              <DropdownMenuItem onSelect={() => duplicate.mutate(row)}>
                Duplicate
              </DropdownMenuItem>
              <DropdownMenuItem
                danger
                onSelect={() => requestDelete(String(row.id ?? ""))}
              >
                Delete
              </DropdownMenuItem>
            </DropdownMenu>
          )
        }
        isSelectable={(row) => !isReserved(row)}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No workspace templates yet"
        emptyGuidance="A template describes how workspaces are materialised."
      />
      <TemplateForm
        open={formOpen}
        onOpenChange={setFormOpen}
        row={editing}
        onSubmit={async (body) => {
          if (editing) {
            await apiPut(
              `/workspace_templates/${encodeURIComponent(String(editing.id))}`,
              body,
            );
          } else {
            await apiPost("/workspace_templates", body);
          }
          queryClient.invalidateQueries({
            queryKey: ["platform", "/workspace_templates"],
          });
        }}
      />
      {dialog}
    </div>
  );
}

// ---- form ---------------------------------------------------------------

const BACKEND_KINDS = ["local", "container", "kubernetes"] as const;

function TemplateForm({
  open,
  onOpenChange,
  row,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  row: WorkspaceTemplate | null;
  onSubmit: (body: Record<string, unknown>) => Promise<void>;
}) {
  const [description, setDescription] = useState("");
  const [providerId, setProviderId] = useState("");
  const [backendKind, setBackendKind] = useState("local");
  const [image, setImage] = useState("");
  const [privileged, setPrivileged] = useState(false);
  const [envRows, setEnvRows] = useState<KeyValueRow[]>([]);
  const [initCommands, setInitCommands] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const providers = useQuery({
    queryKey: ["platform", "/workspace_providers", "options"],
    queryFn: ({ signal }) =>
      apiGet<{ items: WorkspaceProvider[] }>("/workspace_providers?limit=200", {
        signal,
      }),
    enabled: open,
  });

  useEffect(() => {
    if (!open) return;
    setError(null);
    if (row) {
      setDescription(row.description ?? "");
      setProviderId(row.provider_id ?? "");
      setBackendKind(row.backend?.kind ?? "local");
      setImage(row.backend?.image ?? "");
      setPrivileged(Boolean(row.backend?.privileged));
      setEnvRows(
        Object.entries(row.env ?? {}).map(([key, value]) => ({
          key,
          value: String(value),
        })),
      );
      setInitCommands((row.init_commands ?? []).join("\n"));
    } else {
      setDescription("");
      setProviderId("");
      setBackendKind("local");
      setImage("");
      setPrivileged(false);
      setEnvRows([]);
      setInitCommands("");
    }
  }, [open, row]);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      const env: Record<string, string> = {};
      for (const r of envRows) {
        if (r.key.trim()) env[r.key.trim()] = r.value;
      }
      const backend: Record<string, unknown> =
        backendKind === "local"
          ? { kind: "local", privileged }
          : { kind: backendKind, image: image.trim() };
      const body: Record<string, unknown> = {
        description: description.trim(),
        provider_id: providerId,
        backend,
        env,
      };
      const commands = initCommands
        .split("\n")
        .map((c) => c.trim())
        .filter(Boolean);
      if (commands.length) body.init_commands = commands;
      await onSubmit(body);
      onOpenChange(false);
    } catch (err) {
      setError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Sheet
      open={open}
      onOpenChange={onOpenChange}
      title={row ? "Edit template" : "New template"}
      width={480}
    >
      <div className="flex flex-col gap-4">
        <Banner tone="warn" title="Admin-only fields">
          Only an admin can set or change these fields, and only an admin can
          edit or delete a template that has any of them set. Users can still
          create workspaces from such a template and run their own commands next
          to its mounts, secrets and service account, so do not put
          host-privileged mounts, secrets or a service account with real
          permissions in a template ordinary users may use. Kubernetes overlays
          must also stay on the server's allowlist.
        </Banner>
        <FormField label="Description" required>
          <Input
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </FormField>
        <FormField label="Workspace provider" required>
          <Select
            options={(providers.data?.items ?? [])
              .filter((p) => p.id)
              .map((p) => ({
                value: String(p.id),
                label: `${p.id} (${p.provider ?? "?"})`,
              }))}
            value={providerId}
            onValueChange={setProviderId}
            placeholder="Select a provider"
            aria-label="Workspace provider"
          />
        </FormField>
        <FormField label="Backend" required>
          <Select
            options={BACKEND_KINDS.map((k) => ({ value: k, label: k }))}
            value={backendKind}
            onValueChange={setBackendKind}
            aria-label="Backend"
          />
        </FormField>
        {backendKind === "local" ? (
          <div className="flex items-center gap-2 text-[13px] text-text">
            <Switch
              checked={privileged}
              onCheckedChange={setPrivileged}
              aria-label="Privileged"
            />
            <span aria-hidden="true">Privileged</span>
          </div>
        ) : (
          <FormField label="Image" required>
            <Input value={image} onChange={(e) => setImage(e.target.value)} />
          </FormField>
        )}
        <FormField label="Environment">
          <KeyValueEditor rows={envRows} onChange={setEnvRows} masked />
        </FormField>
        <FormField
          label="Init commands"
          help="One command per line, run after files land."
        >
          <Textarea
            rows={4}
            value={initCommands}
            onChange={(e) => setInitCommands(e.target.value)}
          />
        </FormField>
        {error ? (
          <p role="alert" className="text-[13px] text-danger">
            {error}
          </p>
        ) : null}
        <div className="flex justify-end gap-2">
          <Button
            variant="ghost"
            onClick={() => onOpenChange(false)}
            aria-disabled={busy ? true : undefined}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={!description.trim() || !providerId}
            onClick={submit}
          >
            {row ? "Save changes" : "Create template"}
          </Button>
        </div>
      </div>
    </Sheet>
  );
}

export function TemplatesPage() {
  return <TemplateList />;
}
