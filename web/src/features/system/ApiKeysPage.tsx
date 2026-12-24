import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiDelete, apiGet, apiPost, readRefusal } from "@/api/client";
import { UNANNOUNCED_POLL_MS } from "@/api/event-stream";
import { Badge, Button, Dialog, FormField, Input } from "@/components/ui";
import { Copy } from "lucide-react";
import { EntityListPage } from "@/features/platform/shared";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";

interface TokenRow {
  id?: string;
  name?: string;
  prefix?: string;
  scopes?: string[];
  created_at?: string;
  last_used_at?: string | null;
  expires_at?: string | null;
  revoked_at?: string | null;
}

interface CreatedToken {
  id?: string;
  name?: string;
  prefix?: string;
  plaintext?: string;
}

// ---- create key ----------------------------------------------------------

function CreateKeyDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [scopes, setScopes] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<CreatedToken | null>(null);
  const [copied, setCopied] = useState(false);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      const res = await apiPost<CreatedToken>("/auth/tokens", {
        name: name.trim(),
        ...(scopes.trim()
          ? {
              scopes: scopes
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean),
            }
          : {}),
      });
      setCreated(res);
      await queryClient.invalidateQueries({
        queryKey: ["system", "api-tokens"],
      });
    } catch (err) {
      setError(readRefusal(err, "Could not create the key").message);
    } finally {
      setBusy(false);
    }
  };

  const close = () => {
    setCreated(null);
    setName("");
    setScopes("");
    setError(null);
    setCopied(false);
    onClose();
  };

  const copyPlaintext = async () => {
    if (!created?.plaintext) return;
    await navigator.clipboard.writeText(created.plaintext);
    setCopied(true);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => !next && close()}
      title="Create API key"
    >
      {created ? (
        <div className="flex flex-col gap-3" data-testid="token-reveal">
          <p className="text-[13px] font-medium text-text">
            Copy now - this key won't be shown again.
          </p>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 truncate rounded-md border border-border-subtle bg-bg-1 p-2 text-[13px] text-text">
              {created.plaintext}
            </code>
            <Button variant="secondary" size="sm" onClick={copyPlaintext}>
              <Copy aria-hidden="true" size={14} />
              {copied ? "Copied" : "Copy"}
            </Button>
          </div>
          <div className="flex justify-end">
            <Button variant="primary" onClick={close}>
              Done
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          <FormField label="Name" required>
            <Input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="ci-deploy"
            />
          </FormField>
          <FormField
            label="Scopes"
            help="Comma-separated; leave blank for full access."
          >
            <Input value={scopes} onChange={(e) => setScopes(e.target.value)} />
          </FormField>
          {error ? (
            <p role="alert" className="text-[13px] text-danger">
              {error}
            </p>
          ) : null}
          <div className="flex justify-end gap-2">
            <Button
              variant="ghost"
              onClick={close}
              aria-disabled={busy ? true : undefined}
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              busy={busy}
              disabled={!name.trim()}
              onClick={submit}
            >
              Create key
            </Button>
          </div>
        </div>
      )}
    </Dialog>
  );
}

// ---- list ----------------------------------------------------------------

export function ApiKeysPage() {
  const queryClient = useQueryClient();
  const tokens = useQuery({
    queryKey: ["system", "api-tokens"],
    queryFn: ({ signal }) =>
      apiGet<{ items: TokenRow[] }>("/auth/tokens", { signal }),
    refetchInterval: UNANNOUNCED_POLL_MS,
  });
  const [createOpen, setCreateOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const limit = 50;

  const items = (tokens.data?.items ?? []).slice(offset, offset + limit);
  const total = tokens.data?.items?.length ?? null;

  const revoke = async (ids: string[]) => {
    await Promise.all(
      ids.map((id) => apiDelete(`/auth/tokens/${encodeURIComponent(id)}`)),
    );
    await queryClient.invalidateQueries({ queryKey: ["system", "api-tokens"] });
  };

  return (
    <>
      <EntityListPage<TokenRow>
        title="API keys"
        noun="api keys"
        singular="api key"
        total={total}
        items={items}
        getId={(row) => String(row.id ?? "")}
        loading={tokens.isLoading}
        error={tokens.error}
        onRetry={() => tokens.refetch()}
        onNew={() => setCreateOpen(true)}
        newLabel="Create API key"
        renderRow={(row) => (
          <div className="flex w-full flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span className="text-[14px] font-medium text-text">
                {row.name}
              </span>
              <code className="rounded bg-bg-2 px-1.5 py-0.5 text-[12px] text-text-muted">
                {row.prefix}...
              </code>
              {row.revoked_at ? (
                <Badge tone="danger">revoked</Badge>
              ) : (
                <Badge tone="success">active</Badge>
              )}
            </span>
            <span className="tabular-nums text-[13px] text-text-muted">
              created{" "}
              <span title={formatFullDate(row.created_at)}>
                {formatRelativeDate(row.created_at)}
              </span>
              {row.last_used_at ? (
                <>
                  {" - last used "}
                  <span title={formatFullDate(row.last_used_at)}>
                    {formatRelativeDate(row.last_used_at)}
                  </span>
                </>
              ) : null}
              {row.expires_at ? (
                <>
                  {" - expires "}
                  <span>{formatFullDate(row.expires_at)}</span>
                </>
              ) : null}
            </span>
          </div>
        )}
        isSelectable={(row) => !row.revoked_at}
        onDeleteSelected={revoke}
        offset={offset}
        limit={limit}
        onPageChange={setOffset}
        emptyHeading="No API keys yet"
        emptyGuidance="An API key lets a script call the platform without a session."
      />
      <CreateKeyDialog open={createOpen} onClose={() => setCreateOpen(false)} />
    </>
  );
}
