import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import {
  Badge,
  Button,
  FormField,
  Input,
  Sheet,
  Skeleton,
  Switch,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
} from "@/components/ui";
import { Copy } from "lucide-react";
import {
  EntityListPage,
  useBulkDelete,
  useEntityPage,
} from "@/features/platform/shared";
import { notifyError, notifySuccess } from "@/lib/notify";

interface OidcRow {
  id?: string | null;
  name?: string;
  discovery_url?: string;
  client_id?: string;
  client_secret?: string | null;
  scopes?: string[];
  enabled?: boolean;
}

interface SsoSettings {
  sso_jit_enabled?: boolean;
  sso_default_access?: string | null;
}

function callbackUrl(id: string): string {
  return `${window.location.origin}/v1/auth/sso/${encodeURIComponent(id)}/callback`;
}

// ---- provider editor -----------------------------------------------------

function ProviderForm({
  open,
  onClose,
  editing,
}: {
  open: boolean;
  onClose: () => void;
  editing: OidcRow | null;
}) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [discoveryUrl, setDiscoveryUrl] = useState("");
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [scopes, setScopes] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [seededId, setSeededId] = useState<string | null>(null);
  const currentId = editing?.id ?? null;
  if (open && currentId !== seededId) {
    setSeededId(currentId);
    setName(editing?.name ?? "");
    setDiscoveryUrl(editing?.discovery_url ?? "");
    setClientId(editing?.client_id ?? "");
    setClientSecret("");
    setScopes((editing?.scopes ?? []).join(", "));
    setEnabled(editing?.enabled ?? true);
    setError(null);
  }
  if (!open && seededId !== null) setSeededId(null);

  const submit = async () => {
    setError(null);
    setBusy(true);
    const body = {
      name: name.trim(),
      discovery_url: discoveryUrl.trim(),
      client_id: clientId.trim(),
      ...(clientSecret.trim() ? { client_secret: clientSecret.trim() } : {}),
      ...(scopes.trim()
        ? {
            scopes: scopes
              .split(",")
              .map((s) => s.trim())
              .filter(Boolean),
          }
        : {}),
      enabled,
    };
    try {
      if (editing?.id) {
        await apiPut(
          `/admin/oidc-providers/${encodeURIComponent(editing.id)}`,
          body,
        );
      } else {
        await apiPost("/admin/oidc-providers", body);
      }
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/admin/oidc-providers"],
      });
      notifySuccess(editing?.id ? "Provider saved" : "Provider created");
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not save the provider").message);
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
      title={editing?.id ? "Edit OIDC provider" : "New OIDC provider"}
      width={480}
    >
      <div className="flex flex-col gap-4">
        <FormField label="Name" required>
          <Input value={name} onChange={(e) => setName(e.target.value)} />
        </FormField>
        <FormField
          label="Discovery URL"
          required
          help="The issuer's .well-known/openid-configuration URL."
        >
          <Input
            value={discoveryUrl}
            onChange={(e) => setDiscoveryUrl(e.target.value)}
          />
        </FormField>
        <FormField label="Client ID" required>
          <Input
            value={clientId}
            onChange={(e) => setClientId(e.target.value)}
          />
        </FormField>
        <FormField
          label="Client secret"
          help={
            editing?.id ? "Leave blank to keep the current secret." : undefined
          }
        >
          <Input
            type="password"
            autoComplete="new-password"
            value={clientSecret}
            onChange={(e) => setClientSecret(e.target.value)}
          />
        </FormField>
        <FormField
          label="Scopes"
          help="Comma-separated; leave blank for the default."
        >
          <Input value={scopes} onChange={(e) => setScopes(e.target.value)} />
        </FormField>
        {editing?.id ? (
          <div className="flex items-center gap-2">
            <p className="text-[13px] text-text-muted">Callback URL:</p>
            <code className="min-w-0 flex-1 truncate text-[12px] text-text">
              {callbackUrl(editing.id)}
            </code>
            <Button
              variant="ghost"
              size="icon"
              aria-label="Copy callback URL"
              onClick={() =>
                void navigator.clipboard.writeText(
                  callbackUrl(editing.id as string),
                )
              }
            >
              <Copy aria-hidden="true" size={14} />
            </Button>
          </div>
        ) : null}
        <div className="flex items-center justify-between gap-3">
          <p className="text-[13px] font-medium text-text">Enabled</p>
          <Switch
            aria-label="Enabled"
            checked={enabled}
            onCheckedChange={setEnabled}
          />
        </div>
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
            disabled={!name.trim() || !discoveryUrl.trim() || !clientId.trim()}
            onClick={submit}
          >
            {editing?.id ? "Save changes" : "Create provider"}
          </Button>
        </div>
      </div>
    </Sheet>
  );
}

// ---- providers tab -------------------------------------------------------

function ProvidersTab() {
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<OidcRow>({
    path: "/admin/oidc-providers",
    search,
    offset,
  });
  const bulkDelete = useBulkDelete("/admin/oidc-providers");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<OidcRow | null>(null);

  return (
    <>
      <EntityListPage<OidcRow>
        title="OIDC providers"
        noun="providers"
        singular="provider"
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
        newLabel="New provider"
        renderRow={(row) => (
          <div className="flex w-full flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span className="text-[14px] font-medium text-text">
                {row.name}
              </span>
              {row.enabled ? (
                <Badge tone="success">enabled</Badge>
              ) : (
                <Badge tone="neutral">disabled</Badge>
              )}
            </span>
            <span className="text-[13px] text-text-muted">
              {row.discovery_url}
            </span>
          </div>
        )}
        rowActions={(row) => (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setEditing(row);
              setFormOpen(true);
            }}
          >
            Edit
          </Button>
        )}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No OIDC providers yet"
        emptyGuidance="An OIDC provider lets users sign in with an external identity provider."
      />
      <ProviderForm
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

// ---- sso settings tab ----------------------------------------------------

function SsoSettingsTab() {
  const queryClient = useQueryClient();
  const settings = useQuery({
    queryKey: ["system", "sso-settings"],
    queryFn: ({ signal }) =>
      apiGet<SsoSettings>("/admin/sso-settings", { signal }),
  });
  const [jitEnabled, setJitEnabled] = useState(false);
  const [defaultAccess, setDefaultAccess] = useState("user");
  const [busy, setBusy] = useState(false);

  // Seed once from the loaded row.
  const [seeded, setSeeded] = useState(false);
  if (settings.data && !seeded) {
    setSeeded(true);
    setJitEnabled(Boolean(settings.data.sso_jit_enabled));
    setDefaultAccess(settings.data.sso_default_access ?? "user");
  }

  const dirty =
    settings.data != null &&
    (jitEnabled !== Boolean(settings.data.sso_jit_enabled) ||
      defaultAccess !== (settings.data.sso_default_access ?? "user"));

  const save = async () => {
    setBusy(true);
    try {
      await apiPut("/admin/sso-settings", {
        sso_jit_enabled: jitEnabled,
        sso_default_access: defaultAccess,
      });
      notifySuccess("SSO settings saved");
      await queryClient.invalidateQueries({
        queryKey: ["system", "sso-settings"],
      });
      setSeeded(false);
    } catch (err) {
      notifyError(err, "Could not save SSO settings");
    } finally {
      setBusy(false);
    }
  };

  if (settings.isLoading) {
    return <Skeleton className="h-40 w-full" />;
  }

  return (
    <div className="flex max-w-[52ch] flex-col gap-4">
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-[13px] font-medium text-text">
            Just-in-time provisioning
          </p>
          <p className="text-[12px] text-text-muted">
            Create an account automatically the first time an SSO user signs in.
          </p>
        </div>
        <Switch
          aria-label="Just-in-time provisioning"
          checked={jitEnabled}
          onCheckedChange={setJitEnabled}
        />
      </div>
      <FormField label="Default access for new SSO users">
        <select
          aria-label="Default access"
          value={defaultAccess}
          onChange={(e) => setDefaultAccess(e.target.value)}
          className="h-9 w-full rounded-md border border-border-control bg-bg-1 px-3 text-[14px] text-text"
        >
          <option value="user">User</option>
          <option value="restricted">Restricted</option>
        </select>
      </FormField>
      <div className="flex items-center gap-2">
        {dirty ? <Badge tone="warn">Unsaved changes</Badge> : null}
        <Button
          variant="primary"
          size="sm"
          busy={busy}
          disabled={!dirty}
          onClick={save}
        >
          Save
        </Button>
      </div>
    </div>
  );
}

export function SsoPage() {
  const [tab, setTab] = useState("providers");
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="providers">OIDC Providers</Tab>
          <Tab value="settings">SSO Settings</Tab>
        </TabsList>
        <TabPanel value="providers">
          <ProvidersTab />
        </TabPanel>
        <TabPanel value="settings">
          <SsoSettingsTab />
        </TabPanel>
      </Tabs>
    </div>
  );
}
