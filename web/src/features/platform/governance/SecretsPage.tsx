import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import {
  Button,
  FormField,
  Input,
  Popover,
  Sheet,
  Skeleton,
  Tooltip,
} from "@/components/ui";
import { Check, Copy, Eye, EyeOff, KeyRound, Link2 } from "lucide-react";
import {
  EntityListPage,
  FormSection,
  useBulkDelete,
  useEntityPage,
} from "../shared";
import { notifySuccess } from "@/lib/notify";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";

interface SecretRow {
  id?: string | null;
  name?: string;
  description?: string;
  fingerprint?: string | null;
  updated_at?: string;
  last_used_at?: string | null;
}

function SecretForm({
  open,
  onClose,
  editing,
}: {
  open: boolean;
  onClose: () => void;
  editing: SecretRow | null;
}) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [description, setDescription] = useState("");
  const [showValue, setShowValue] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [seededId, setSeededId] = useState<string | null>(null);
  const currentId = editing?.id ?? null;
  if (open && currentId !== seededId) {
    setSeededId(currentId);
    setName(editing?.name ?? "");
    setValue("");
    setDescription(editing?.description ?? "");
    setShowValue(false);
    setError(null);
  }
  if (!open && seededId !== null) setSeededId(null);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      if (editing?.id) {
        await apiPut(`/secrets/${encodeURIComponent(editing.id)}`, {
          name: editing.name,
          value,
          description: description.trim(),
        });
      } else {
        await apiPost("/secrets", {
          name: name.trim(),
          value,
          description: description.trim(),
        });
      }
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/secrets"],
      });
      notifySuccess(editing?.id ? "Secret rotated" : "Secret created");
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not save the secret").message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Sheet
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title={editing?.id ? "Rotate secret" : "New secret"}
      width={440}
      footer={
        <div className="flex justify-end gap-2">
          <Button
            variant="ghost"
            onClick={onClose}
            aria-disabled={busy ? true : undefined}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={!name.trim() || !value}
            onClick={submit}
          >
            {editing?.id ? "Rotate secret" : "Create secret"}
          </Button>
        </div>
      }
    >
      <div className="flex flex-col gap-4">
        <FormSection title="Secret">
          <FormField
            label="Name"
            required
            help={
              editing?.id
                ? "Locked: the name cannot change after create."
                : `Used in \${secret:NAME} placeholders.`
            }
          >
            <Input
              value={name}
              onChange={(e) => setName(e.target.value)}
              disabled={Boolean(editing?.id)}
              placeholder="OPENAI_API_KEY"
            />
          </FormField>
          <FormField label="Value" required>
            <div className="relative">
              <Input
                type={showValue ? "text" : "password"}
                autoComplete="new-password"
                value={value}
                onChange={(e) => setValue(e.target.value)}
                className="pr-10"
              />
              <Button
                variant="ghost"
                size="icon"
                aria-label={showValue ? "Hide value" : "Show value"}
                className="absolute right-1 top-1/2 -translate-y-1/2"
                onClick={() => setShowValue((s) => !s)}
              >
                {showValue ? (
                  <EyeOff aria-hidden="true" size={15} />
                ) : (
                  <Eye aria-hidden="true" size={15} />
                )}
              </Button>
            </div>
          </FormField>
          <FormField label="Description">
            <Input
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </FormField>
        </FormSection>
        {error ? (
          <p role="alert" className="text-[13px] text-danger">
            {error}
          </p>
        ) : null}
      </div>
    </Sheet>
  );
}

// A copyable `${secret:NAME}` reference pill: clicking copies the token and
// flashes a green check for 1.5s.
function ReferenceToken({ name }: { name?: string }) {
  const [copied, setCopied] = useState(false);
  const token = `\${secret:${name ?? ""}}`;
  const copy = async () => {
    await navigator.clipboard.writeText(token);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1500);
  };
  return (
    <button
      type="button"
      aria-label={`Copy reference for ${name ?? ""}`}
      className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-border-subtle bg-bg-2 px-2 py-1 font-mono text-[12px] text-text-secondary transition-colors duration-150 hover:bg-bg-hover"
      onClick={() => void copy()}
    >
      <span className="truncate">{token}</span>
      {copied ? (
        <Check aria-hidden="true" size={13} className="shrink-0 text-success" />
      ) : (
        <Copy aria-hidden="true" size={13} className="shrink-0" />
      )}
    </button>
  );
}

// The "Used by" popover: lists the rows that reference this secret (fetched
// when opened), or a calm empty note. The references read is keyed by the row
// id (the storage key the endpoint resolves).
function UsedByButton({ secretId }: { secretId: string }) {
  const [open, setOpen] = useState(false);
  const refs = useQuery({
    queryKey: ["platform", "/secrets", secretId, "references"],
    queryFn: ({ signal }) =>
      apiGet<Array<{ kind?: string; id?: string; field?: string }>>(
        `/secrets/${encodeURIComponent(secretId)}/references`,
        { signal },
      ),
    enabled: open,
  });
  return (
    <Popover
      open={open}
      onOpenChange={setOpen}
      trigger={
        <Button variant="secondary" size="sm">
          <Link2 aria-hidden="true" size={14} />
          Used by
        </Button>
      }
    >
      <div className="w-60">
        <p className="mb-2 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
          Referenced by
        </p>
        {refs.isLoading ? (
          <Skeleton className="h-10 w-full" />
        ) : refs.error ? (
          <p className="text-[13px] text-danger">Could not load references.</p>
        ) : (refs.data?.length ?? 0) === 0 ? (
          <p className="text-[13px] text-text-muted">
            Not referenced by any provider or toolset
          </p>
        ) : (
          <ul className="flex flex-col gap-1">
            {(refs.data ?? []).map((ref) => (
              <li key={`${ref.kind ?? ""}:${ref.id ?? ""}:${ref.field ?? ""}`}>
                <span className="font-mono text-[13px] text-text">
                  {ref.id ?? ref.field ?? ""}
                </span>
                {ref.kind ? (
                  <span className="ml-1 text-[12px] text-text-muted">
                    ({ref.kind})
                  </span>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </div>
    </Popover>
  );
}

export function SecretsPage() {
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<SecretRow>({ path: "/secrets", search, offset });
  const bulkDelete = useBulkDelete("/secrets");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<SecretRow | null>(null);

  return (
    <>
      <EntityListPage<SecretRow>
        title="Secrets"
        noun="secrets"
        singular="secret"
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
        newLabel="New secret"
        columns={[
          {
            key: "name",
            header: "Secret Name",
            render: (row) => (
              <span className="flex items-center gap-2">
                <KeyRound
                  aria-hidden="true"
                  size={15}
                  className="shrink-0 text-text-muted"
                />
                <span className="flex flex-col">
                  <span className="text-[14px] font-medium text-text">
                    {row.name}
                  </span>
                  <span className="font-mono text-[12px] text-text-muted">
                    {row.fingerprint ?? "sealed"}
                  </span>
                </span>
              </span>
            ),
          },
          {
            key: "reference",
            header: "Reference Token",
            hideOnMobile: true,
            render: (row) => <ReferenceToken name={row.name} />,
          },
          {
            key: "updated",
            header: "Updated",
            align: "right",
            hideOnMobile: true,
            render: (row) =>
              row.updated_at ? (
                <Tooltip content={formatFullDate(row.updated_at)}>
                  <span className="tabular-nums text-[13px] text-text-muted">
                    {formatRelativeDate(row.updated_at)}
                  </span>
                </Tooltip>
              ) : (
                <span className="tabular-nums text-[13px] text-text-muted">
                  -
                </span>
              ),
          },
        ]}
        rowActions={(row) => (
          <span className="flex items-center gap-1">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                setEditing(row);
                setFormOpen(true);
              }}
            >
              Rotate
            </Button>
            <UsedByButton secretId={String(row.id ?? "")} />
          </span>
        )}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No secrets yet"
        emptyGuidance="A secret stores a credential the platform can inject into runs."
      />
      <SecretForm
        open={formOpen}
        editing={editing}
        onClose={() => {
          setFormOpen(false);
          setEditing(null);
        }}
      />
    </>
  );
}
