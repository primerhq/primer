import { useEffect, useId, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { apiPost, readRefusal } from "@/api/client";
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
  useEditRow,
  useEntityDelete,
  useEntityPage,
} from "../shared";
import type { KeyValueRow } from "../shared";
import { useProviderChoices } from "../shared/use-provider-choices";
import type { ProviderChoice } from "../shared/use-provider-choices";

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

// Why a remote machine cannot run this kind; null when it can, when it has
// reported nothing, or for any other provider.
function unavailableReason(
  provider: ProviderChoice | undefined,
  kind: string,
): string | null {
  if (provider?.kind !== "remote" || provider.machine_kinds == null)
    return null;
  const offered = provider.machine_kinds.find((k) => k.kind === kind);
  if (offered?.available) return null;
  return offered?.reason ?? "This machine does not offer it.";
}

// What to say about the chosen kind on a remote machine: where the offer came
// from, and what an available kind is limited to.
function kindNote(
  provider: ProviderChoice | undefined,
  kind: string,
): string | undefined {
  if (provider?.kind !== "remote") return undefined;
  if (provider.machine_kinds == null)
    return "This machine has not reported what it can run.";
  const offered = provider.machine_kinds.find((k) => k.kind === kind);
  const notes = [
    provider.online === false
      ? "This machine is offline. This is its last report."
      : null,
    offered?.available && offered.reason
      ? `On this machine: ${offered.reason}.`
      : null,
  ].filter(Boolean);
  return notes.join(" ") || undefined;
}

// What the form holds.
interface Draft {
  description: string;
  providerId: string;
  backendKind: string;
  image: string;
  privileged: boolean;
  envRows: KeyValueRow[];
  initCommands: string;
}

const BLANK: Draft = {
  description: "",
  providerId: "",
  backendKind: "local",
  image: "",
  privileged: false,
  envRows: [],
  initCommands: "",
};

function draftOf(row: WorkspaceTemplate): Draft {
  return {
    description: row.description ?? "",
    providerId: row.provider_id ?? "",
    backendKind: row.backend?.kind ?? "local",
    image: row.backend?.image ?? "",
    privileged: Boolean(row.backend?.privileged),
    envRows: Object.entries(row.env ?? {}).map(([key, value]) => ({
      key,
      value: String(value),
    })),
    initCommands: (row.init_commands ?? []).join("\n"),
  };
}

// The body the form sends for what it shows. An edit lays only what differs
// from the opened row over the stored one, so an untouched command of several
// lines is not split apart.
function bodyOf(draft: Draft) {
  const env: Record<string, string> = {};
  for (const r of draft.envRows) {
    if (r.key.trim()) env[r.key.trim()] = r.value;
  }
  return {
    description: draft.description.trim(),
    provider_id: draft.providerId,
    backend:
      draft.backendKind === "local"
        ? { kind: draft.backendKind, privileged: draft.privileged }
        : { kind: draft.backendKind, image: draft.image.trim() },
    env,
    init_commands: draft.initCommands
      .split("\n")
      .map((c) => c.trim())
      .filter(Boolean),
  };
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
        onCreate={async (body) => {
          await apiPost("/workspace_templates", body);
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
  onCreate,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  // The listed row to edit, or null when creating.
  row: WorkspaceTemplate | null;
  // Sends a new template. An edit saves itself, over the stored row.
  onCreate: (body: Record<string, unknown>) => Promise<void>;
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
  const privilegedHelpId = useId();
  const imagesId = useId();
  // An edit is filled from the row as stored now, not as it was listed.
  const existing = useEditRow<WorkspaceTemplate>(
    "/workspace_templates",
    open && row?.id != null ? String(row.id) : null,
    (stored) => bodyOf(draftOf(stored)),
  );
  const stored = row ? existing.row : undefined;
  // A stored command may span several lines; the textarea cannot show that.
  const storedCommands = stored?.init_commands ?? [];

  const providers = useProviderChoices(open);
  const provider = providers.data?.items.find((p) => p.id === providerId);
  const kindProblem = unavailableReason(provider, backendKind);
  // A kind that is down now does not block an edit that leaves the provider
  // and the kind as they were.
  const picksUnavailableKind =
    kindProblem != null &&
    (providerId !== stored?.provider_id ||
      backendKind !== stored?.backend?.kind);

  useEffect(() => {
    if (!open) return;
    setError(null);
    // Blank for a new template, and until the stored one is here.
    const draft = row && existing.row ? draftOf(existing.row) : BLANK;
    setDescription(draft.description);
    setProviderId(draft.providerId);
    setBackendKind(draft.backendKind);
    setImage(draft.image);
    setPrivileged(draft.privileged);
    setEnvRows(draft.envRows);
    setInitCommands(draft.initCommands);
  }, [open, row, existing.row]);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      const body = bodyOf({
        description,
        providerId,
        backendKind,
        image,
        privileged,
        envRows,
        initCommands,
      });
      if (row) await existing.save(body);
      else await onCreate(body);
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
            options={(providers.data?.items ?? []).map((p) => ({
              value: p.id,
              label: `${p.id} (${p.label})`,
            }))}
            value={providerId}
            onValueChange={setProviderId}
            placeholder="Select a provider"
            aria-label="Workspace provider"
          />
        </FormField>
        <FormField
          label="Backend"
          required
          help={kindNote(provider, backendKind)}
          error={
            kindProblem != null
              ? `This machine cannot run ${backendKind}: ${kindProblem}`
              : undefined
          }
        >
          <Select
            options={BACKEND_KINDS.map((k) => {
              const reason = unavailableReason(provider, k);
              return {
                value: k,
                label: k,
                disabled: reason != null,
                hint: reason ?? undefined,
              };
            })}
            value={backendKind}
            onValueChange={setBackendKind}
            aria-label="Backend"
          />
        </FormField>
        {backendKind === "local" ? (
          <div className="flex flex-col gap-1">
            <div className="flex items-center gap-2 text-[13px] text-text">
              <Switch
                checked={privileged}
                onCheckedChange={setPrivileged}
                aria-label="Privileged"
                aria-describedby={privilegedHelpId}
              />
              <span aria-hidden="true">Privileged</span>
            </div>
            <p id={privilegedHelpId} className="text-[12px] text-text-muted">
              {provider?.kind === "remote"
                ? "A privileged template runs without the sandbox, with all the rights of the user the machine program runs as. The machine's owner must also allow it (local.allow_privileged)."
                : "A privileged template runs without the sandbox, with all the rights of the user primer runs as."}
            </p>
          </div>
        ) : (
          <FormField
            label="Image"
            required
            help="The list offers the images published with this version. Agents that open web pages need the one with a browser."
          >
            <Input
              value={image}
              onChange={(e) => setImage(e.target.value)}
              list={imagesId}
            />
            <datalist id={imagesId}>
              {provider?.default_image ? (
                <option value={provider.default_image}>Standard</option>
              ) : null}
              {provider?.browser_image ? (
                <option value={provider.browser_image}>With a browser</option>
              ) : null}
            </datalist>
          </FormField>
        )}
        <FormField label="Environment">
          <KeyValueEditor rows={envRows} onChange={setEnvRows} masked />
        </FormField>
        <FormField
          label="Init commands"
          help={
            storedCommands.some((c) => c.includes("\n"))
              ? "One command per line, run after files land. A stored command spans several lines: changing this field splits it."
              : "One command per line, run after files land."
          }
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
        {existing.error ? (
          <p role="alert" className="text-[13px] text-danger">
            {readRefusal(existing.error).message}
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
            disabled={
              !description.trim() ||
              !providerId ||
              picksUnavailableKind ||
              (row != null && stored === undefined)
            }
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
