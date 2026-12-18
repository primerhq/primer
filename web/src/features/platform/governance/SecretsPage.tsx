import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { apiPost, apiPut, readRefusal } from "@/api/client";
import { Badge, Button, FormField, Input, Sheet } from "@/components/ui";
import { Copy, Eye, EyeOff } from "lucide-react";
import {
  EntityListPage,
  FormSection,
  useBulkDelete,
  useEntityPage,
} from "../shared";
import { notifySuccess } from "@/lib/notify";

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
                <span className="text-[14px] font-medium text-text">
                  {row.name}
                </span>
                {row.fingerprint ? (
                  <Badge tone="neutral">
                    <span className="font-mono">{row.fingerprint}</span>
                  </Badge>
                ) : (
                  <Badge tone="neutral">sealed</Badge>
                )}
              </span>
            ),
          },
          {
            key: "reference",
            header: "Reference Token",
            hideOnMobile: true,
            render: (row) => (
              <span className="flex items-center gap-1">
                <code className="rounded bg-bg-2 px-1.5 py-0.5 font-mono text-[12px] text-text-secondary">
                  {`\${secret:${row.name ?? ""}}`}
                </code>
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label={`Copy reference for ${row.name ?? ""}`}
                  onClick={() =>
                    void navigator.clipboard.writeText(
                      `\${secret:${row.name ?? ""}}`,
                    )
                  }
                >
                  <Copy aria-hidden="true" size={14} />
                </Button>
              </span>
            ),
          },
          {
            key: "updated",
            header: "Updated",
            align: "right",
            hideOnMobile: true,
            render: (row) => (
              <span className="tabular-nums text-[13px] text-text-muted">
                {row.updated_at ?? "-"}
              </span>
            ),
          },
        ]}
        rowActions={(row) => (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setEditing(row);
              setFormOpen(true);
            }}
          >
            Rotate
          </Button>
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
