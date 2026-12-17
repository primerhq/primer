import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  apiDelete,
  apiGet,
  apiPost,
  apiPut,
  ApiError,
  readRefusal,
} from "@/api/client";
import {
  Badge,
  Banner,
  Button,
  Dialog,
  FormField,
  Select,
  Skeleton,
} from "@/components/ui";
import { ConfirmDialog } from "@/features/platform/shared";
import { notifyError, notifySuccess } from "@/lib/notify";

interface ConfigRow {
  id?: string;
  embedding_provider_id?: string;
  embedding_model?: string;
  search_provider_id?: string;
  activated_at?: string | null;
}

interface NotConfigured {
  configured: false;
}

interface BootstrapStatus {
  status?: string;
  phase?: string | null;
  phase_done?: number;
  phase_total?: number | null;
}

interface ProviderOption {
  id?: string;
}

const BOOTSTRAP_TONE: Record<
  string,
  "success" | "warn" | "danger" | "neutral"
> = {
  succeeded: "success",
  running: "warn",
  failed: "danger",
  idle: "neutral",
};

// ---- configure dialog ----------------------------------------------------

function ConfigureDialog({
  open,
  onClose,
  existing,
}: {
  open: boolean;
  onClose: () => void;
  existing: ConfigRow | null;
}) {
  const queryClient = useQueryClient();
  const embeddingProviders = useQuery({
    queryKey: ["system", "embedding-providers"],
    queryFn: ({ signal }) =>
      apiGet<{ items: ProviderOption[] }>("/embedding_providers?limit=200", {
        signal,
      }),
    enabled: open,
  });
  const searchProviders = useQuery({
    queryKey: ["system", "ssp"],
    queryFn: ({ signal }) =>
      apiGet<{ items: ProviderOption[] }>("/ssp?limit=200", { signal }),
    enabled: open,
  });

  const [embeddingProviderId, setEmbeddingProviderId] = useState(
    existing?.embedding_provider_id ?? "",
  );
  const [embeddingModel, setEmbeddingModel] = useState(
    existing?.embedding_model ?? "",
  );
  const [searchProviderId, setSearchProviderId] = useState(
    existing?.search_provider_id ?? "",
  );
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      await apiPut("/internal_collections/config", {
        embedding_provider_id: embeddingProviderId,
        embedding_model: embeddingModel.trim(),
        search_provider_id: searchProviderId,
      });
      notifySuccess("Internal collections configured");
      await queryClient.invalidateQueries({
        queryKey: ["system", "internal-collections-config"],
      });
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not save the config").message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => !next && onClose()}
      title="Configure internal collections"
    >
      <div className="flex flex-col gap-4">
        <FormField label="Embedding provider" required>
          <Select
            aria-label="Embedding provider"
            value={embeddingProviderId}
            onValueChange={setEmbeddingProviderId}
            options={(embeddingProviders.data?.items ?? []).map((p) => ({
              value: String(p.id ?? ""),
              label: String(p.id ?? ""),
            }))}
            placeholder="Pick a provider"
          />
        </FormField>
        <FormField label="Embedding model" required>
          <input
            aria-label="Embedding model"
            value={embeddingModel}
            onChange={(e) => setEmbeddingModel(e.target.value)}
            className="h-9 w-full rounded-md border border-border-control bg-bg-1 px-3 text-[14px] text-text"
          />
        </FormField>
        <FormField label="Search provider" required>
          <Select
            aria-label="Search provider"
            value={searchProviderId}
            onValueChange={setSearchProviderId}
            options={(searchProviders.data?.items ?? []).map((p) => ({
              value: String(p.id ?? ""),
              label: String(p.id ?? ""),
            }))}
            placeholder="Pick a provider"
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
            onClick={onClose}
            aria-disabled={busy ? true : undefined}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={
              !embeddingProviderId ||
              !embeddingModel.trim() ||
              !searchProviderId
            }
            onClick={submit}
          >
            {existing ? "Save config" : "Configure"}
          </Button>
        </div>
      </div>
    </Dialog>
  );
}

// ---- page ----------------------------------------------------------------

export function InternalCollectionsPage() {
  const queryClient = useQueryClient();
  const config = useQuery({
    queryKey: ["system", "internal-collections-config"],
    queryFn: async ({ signal }) => {
      try {
        return await apiGet<ConfigRow | NotConfigured>(
          "/internal_collections/config?allow_missing=true",
          { signal },
        );
      } catch (err) {
        // A 404 means "not configured / off": an ordinary state, not an
        // error. Render the calm setup card, never an error toast.
        if (err instanceof ApiError && err.status === 404) {
          return { configured: false as const };
        }
        throw err;
      }
    },
  });
  const bootstrap = useQuery({
    queryKey: ["system", "internal-collections-bootstrap"],
    queryFn: ({ signal }) =>
      apiGet<BootstrapStatus>("/internal_collections/bootstrap/status", {
        signal,
      }),
    enabled: !config.isLoading && !isNotConfigured(config.data),
  });

  const [configureOpen, setConfigureOpen] = useState(false);
  const [reindexBusy, setReindexBusy] = useState(false);
  const [deactivateOpen, setDeactivateOpen] = useState(false);
  const [deactivateBusy, setDeactivateBusy] = useState(false);

  const row = config.data;
  const notConfigured = isNotConfigured(row);

  const reindex = async () => {
    setReindexBusy(true);
    try {
      await apiPost("/internal_collections/bootstrap");
      notifySuccess("Reindex started");
      await queryClient.invalidateQueries({
        queryKey: ["system", "internal-collections-bootstrap"],
      });
    } catch (err) {
      notifyError(err, "Could not start the reindex");
    } finally {
      setReindexBusy(false);
    }
  };

  const deactivate = async () => {
    setDeactivateBusy(true);
    try {
      await apiDelete("/internal_collections/config");
      notifySuccess("Internal collections deactivated");
      setDeactivateOpen(false);
      await queryClient.invalidateQueries({
        queryKey: ["system", "internal-collections-config"],
      });
    } catch (err) {
      notifyError(err, "Could not deactivate internal collections");
    } finally {
      setDeactivateBusy(false);
    }
  };

  if (config.isLoading) {
    return (
      <div className="flex flex-col gap-3">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-32 w-full" />
      </div>
    );
  }

  // A real load failure (not the expected 404) gets an error banner.
  if (config.error && !notConfigured) {
    return (
      <div className="flex max-w-[60ch] flex-col gap-4">
        <h1 className="text-[18px] font-semibold text-text">
          Internal collections
        </h1>
        <Banner
          tone="danger"
          title="Couldn't load the internal collections config"
          onRetry={() => config.refetch()}
        >
          {readRefusal(config.error, "Request failed").message}
        </Banner>
      </div>
    );
  }

  if (notConfigured) {
    return (
      <div className="flex max-w-[60ch] flex-col gap-4">
        <h1 className="text-[18px] font-semibold text-text">
          Internal collections
        </h1>
        <div
          className="rounded-lg border border-border-subtle bg-bg-elev p-5"
          data-testid="not-configured"
        >
          <p className="text-[15px] font-medium text-text">Not configured</p>
          <p className="mt-1 text-[13px] text-text-secondary">
            Internal collections add semantic search over agents, graphs,
            collections, and tools. They are off until you configure a provider.
          </p>
          <div className="mt-3">
            <Button variant="primary" onClick={() => setConfigureOpen(true)}>
              Configure
            </Button>
          </div>
        </div>
        <ConfigureDialog
          open={configureOpen}
          existing={null}
          onClose={() => setConfigureOpen(false)}
        />
      </div>
    );
  }

  const cfg = row as ConfigRow;
  return (
    <div className="flex max-w-[70ch] flex-col gap-4">
      <h1 className="text-[18px] font-semibold text-text">
        Internal collections
      </h1>
      <div className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <dl className="flex flex-col gap-2">
          <div className="flex justify-between gap-4">
            <dt className="text-[13px] text-text-muted">Embedding provider</dt>
            <dd className="text-[14px] text-text">
              {cfg.embedding_provider_id}
            </dd>
          </div>
          <div className="flex justify-between gap-4">
            <dt className="text-[13px] text-text-muted">Embedding model</dt>
            <dd className="text-[14px] text-text">{cfg.embedding_model}</dd>
          </div>
          <div className="flex justify-between gap-4">
            <dt className="text-[13px] text-text-muted">Search provider</dt>
            <dd className="text-[14px] text-text">{cfg.search_provider_id}</dd>
          </div>
          <div className="flex justify-between gap-4">
            <dt className="text-[13px] text-text-muted">Activated</dt>
            <dd className="tabular-nums text-[14px] text-text">
              {cfg.activated_at ?? "not yet"}
            </dd>
          </div>
        </dl>
      </div>

      <div className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <div className="flex items-center justify-between gap-3">
          <h2 className="text-[15px] font-semibold text-text">Index status</h2>
          {bootstrap.data ? (
            <Badge
              tone={BOOTSTRAP_TONE[bootstrap.data.status ?? ""] ?? "neutral"}
            >
              {bootstrap.data.status}
            </Badge>
          ) : null}
        </div>
        {bootstrap.data && typeof bootstrap.data.phase_done === "number" ? (
          <p className="tabular-nums mt-2 text-[13px] text-text-muted">
            {bootstrap.data.phase_done}
            {bootstrap.data.phase_total != null
              ? ` of ${bootstrap.data.phase_total}`
              : ""}{" "}
            documents indexed
            {bootstrap.data.phase ? ` (${bootstrap.data.phase})` : ""}
          </p>
        ) : null}
        <div className="mt-3 flex gap-2">
          <Button
            variant="secondary"
            size="sm"
            busy={reindexBusy}
            onClick={reindex}
          >
            Reindex now
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={() => setConfigureOpen(true)}
          >
            Edit config
          </Button>
          <Button
            variant="danger"
            size="sm"
            onClick={() => setDeactivateOpen(true)}
          >
            Deactivate
          </Button>
        </div>
      </div>

      <ConfigureDialog
        open={configureOpen}
        existing={cfg}
        onClose={() => setConfigureOpen(false)}
      />
      <ConfirmDialog
        open={deactivateOpen}
        onOpenChange={setDeactivateOpen}
        title="Deactivate internal collections?"
        description="This drops the reserved internal collections. Semantic search over them stops until you configure again."
        confirmLabel="Deactivate"
        busy={deactivateBusy}
        onConfirm={deactivate}
      />
    </div>
  );
}

function isNotConfigured(data: ConfigRow | NotConfigured | undefined): boolean {
  if (data == null) return false;
  return (data as NotConfigured).configured === false;
}
