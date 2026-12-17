import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import { useFallbackPollMs } from "@/api/event-stream";
import { notifySuccess } from "@/lib/notify";
import {
  Badge,
  Button,
  FormField,
  Input,
  Select,
  Sheet,
  Switch,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
} from "@/components/ui";
import { EntityListPage, useBulkDelete, useEntityPage } from "../shared";

interface ChannelProviderRow {
  id?: string | null;
  provider?: string;
}

interface ChannelRow {
  id?: string | null;
  provider_id?: string;
  provider?: string;
  external_id?: string;
  label?: string | null;
  config?: { chats?: { enabled?: boolean } } | null;
}

interface TriggerRow {
  id?: string;
  slug?: string;
  name?: string;
  enabled?: boolean;
  config?: { kind?: string; provider_id?: string; channel_id?: string | null };
}

// ---- channel editor ------------------------------------------------------

function ChannelForm({
  open,
  onClose,
  editing,
}: {
  open: boolean;
  onClose: () => void;
  editing: ChannelRow | null;
}) {
  const queryClient = useQueryClient();
  const providers = useQuery({
    queryKey: ["platform", "/channel_providers", "options"],
    queryFn: ({ signal }) =>
      apiGet<{ items: ChannelProviderRow[] }>("/channel_providers?limit=200", {
        signal,
      }),
  });

  const [providerId, setProviderId] = useState("");
  const [externalId, setExternalId] = useState("");
  const [label, setLabel] = useState("");
  const [chatsEnabled, setChatsEnabled] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Seed the form from the row being edited exactly once per open.
  const [seededId, setSeededId] = useState<string | null>(null);
  const currentId = editing?.id ?? null;
  if (open && currentId !== seededId) {
    setSeededId(currentId);
    setProviderId(editing?.provider_id ?? "");
    setExternalId(editing?.external_id ?? "");
    setLabel(editing?.label ?? "");
    setChatsEnabled(Boolean(editing?.config?.chats?.enabled));
    setError(null);
  }
  if (!open && seededId !== null) setSeededId(null);

  const providerOptions = (providers.data?.items ?? []).map((p) => ({
    value: String(p.id ?? ""),
    label: `${p.provider ?? "provider"} - ${p.id ?? ""}`,
  }));
  const selectedProvider = (providers.data?.items ?? []).find(
    (p) => String(p.id ?? "") === providerId,
  );

  const submit = async () => {
    setError(null);
    setBusy(true);
    const body = {
      provider_id: providerId,
      provider: selectedProvider?.provider ?? "",
      external_id: externalId.trim(),
      ...(label.trim() ? { label: label.trim() } : {}),
      config: { chats: { enabled: chatsEnabled } },
    };
    try {
      if (editing?.id) {
        await apiPut(
          `/channels/${encodeURIComponent(String(editing.id))}`,
          body,
        );
      } else {
        await apiPost("/channels", body);
      }
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/channels"],
      });
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not save the channel").message);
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
      title={editing?.id ? "Edit channel" : "New channel"}
      width={460}
    >
      <div className="flex flex-col gap-4">
        <FormField
          label="Channel provider"
          required
          help="The messaging platform credential this room belongs to."
        >
          <Select
            aria-label="Channel provider"
            value={providerId}
            onValueChange={setProviderId}
            options={providerOptions}
            placeholder="Pick a provider"
          />
        </FormField>
        <FormField
          label="External ID"
          required
          help="The room or chat id on the platform."
        >
          <Input
            value={externalId}
            onChange={(e) => setExternalId(e.target.value)}
            placeholder="C0123ABCD"
          />
        </FormField>
        <FormField label="Label">
          <Input
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            placeholder="Optional friendly name"
          />
        </FormField>
        <div className="flex items-center justify-between gap-3">
          <div>
            <p className="text-[13px] font-medium text-text">
              Start sessions from inbound messages
            </p>
            <p className="text-[12px] text-text-muted">
              When off, this room stays quiet for new sessions.
            </p>
          </div>
          <Switch
            aria-label="Start sessions from inbound messages"
            checked={chatsEnabled}
            onCheckedChange={setChatsEnabled}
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
            disabled={!providerId || !externalId.trim()}
            onClick={submit}
          >
            {editing?.id ? "Save changes" : "Create channel"}
          </Button>
        </div>
      </div>
    </Sheet>
  );
}

// ---- channels tab --------------------------------------------------------

function ChannelsTab() {
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<ChannelRow>({ path: "/channels", search, offset });
  const bulkDelete = useBulkDelete("/channels");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<ChannelRow | null>(null);

  return (
    <>
      <EntityListPage<ChannelRow>
        title="Channels"
        noun="channels"
        singular="channel"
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
        newLabel="New channel"
        renderRow={(row) => (
          <div className="flex w-full flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span className="text-[14px] font-medium text-text">
                {row.label || row.external_id || row.id}
              </span>
              {row.provider ? (
                <Badge tone="neutral">{row.provider}</Badge>
              ) : null}
              {row.config?.chats?.enabled ? (
                <Badge tone="success">sessions on</Badge>
              ) : null}
            </span>
            <span className="text-[13px] text-text-muted">
              {row.external_id} - provider {row.provider_id}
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
        emptyHeading="No channels yet"
        emptyGuidance="A channel is a room on a messaging platform the platform can listen to."
      />
      <ChannelForm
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

// ---- routing rules tab (channel triggers) --------------------------------

// A compact create form for a channel routing rule: a channel trigger that
// listens to one provider (and optionally one room). The detailed per-rule
// bindings (subscriptions) live under each trigger on the Triggers page.
function CreateRuleDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [providerId, setProviderId] = useState("");
  const [channelId, setChannelId] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      await apiPost("/triggers", {
        slug: slug.trim(),
        name: name.trim(),
        config: {
          kind: "channel",
          provider_id: providerId.trim(),
          ...(channelId.trim() ? { channel_id: channelId.trim() } : {}),
          interactive: true,
        },
        enabled,
      });
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/triggers", "channel"],
      });
      notifySuccess("Routing rule created");
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not create the rule").message);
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
      title="New routing rule"
      width={440}
    >
      <div className="flex flex-col gap-4">
        <FormField
          label="Slug"
          required
          help="Lowercase id, letters, digits and dashes."
        >
          <Input value={slug} onChange={(e) => setSlug(e.target.value)} />
        </FormField>
        <FormField label="Name" required>
          <Input value={name} onChange={(e) => setName(e.target.value)} />
        </FormField>
        <FormField
          label="Provider id"
          required
          help="The channel provider this rule listens to."
        >
          <Input
            value={providerId}
            onChange={(e) => setProviderId(e.target.value)}
          />
        </FormField>
        <FormField
          label="Channel id"
          help="Optional; leave blank to listen to every channel."
        >
          <Input
            value={channelId}
            onChange={(e) => setChannelId(e.target.value)}
          />
        </FormField>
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
            disabled={!slug.trim() || !name.trim() || !providerId.trim()}
            onClick={submit}
          >
            Create rule
          </Button>
        </div>
      </div>
    </Sheet>
  );
}

function RoutingRulesTab() {
  const [offset, setOffset] = useState(0);
  const limit = 50;
  const triggers = useQuery({
    queryKey: ["platform", "/triggers", "channel"],
    queryFn: ({ signal }) =>
      apiGet<{ items: TriggerRow[]; total: number }>("/triggers?kind=channel", {
        signal,
      }),
    refetchInterval: useFallbackPollMs(30_000),
  });
  const allItems = triggers.data?.items ?? [];
  // The triggers list endpoint answers the whole set at once, so paging is
  // client-side over that set.
  const items = allItems.slice(offset, offset + limit);
  // DELETE /v1/triggers/{id}; invalidates every ["platform", "/triggers"]
  // query, including this tab's own.
  const bulkDelete = useBulkDelete("/triggers");
  const [createOpen, setCreateOpen] = useState(false);

  return (
    <>
      <EntityListPage<TriggerRow>
        title="Routing rules"
        noun="routing rules"
        singular="routing rule"
        total={triggers.data?.total ?? null}
        items={items}
        getId={(row) => String(row.id ?? "")}
        loading={triggers.isLoading}
        error={triggers.error}
        onRetry={() => triggers.refetch()}
        onNew={() => setCreateOpen(true)}
        newLabel="New rule"
        renderRow={(row) => (
          <div className="flex w-full flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span className="text-[14px] font-medium text-text">
                {row.name || row.slug || row.id}
              </span>
              {row.enabled ? (
                <Badge tone="success">enabled</Badge>
              ) : (
                <Badge tone="neutral">disabled</Badge>
              )}
            </span>
            <span className="text-[13px] text-text-muted">
              provider {row.config?.provider_id}
              {row.config?.channel_id
                ? ` - channel ${row.config.channel_id}`
                : " - any channel"}
            </span>
          </div>
        )}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={limit}
        onPageChange={setOffset}
        emptyHeading="No routing rules yet"
        emptyGuidance="A routing rule connects a channel to the sessions it can start."
      />
      <CreateRuleDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
      />
    </>
  );
}

export function ChannelsPage() {
  const [tab, setTab] = useState("channels");
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="channels">Channels</Tab>
          <Tab value="rules">Routing Rules</Tab>
        </TabsList>
        <TabPanel value="channels">
          <ChannelsTab />
        </TabPanel>
        <TabPanel value="rules">
          <RoutingRulesTab />
        </TabPanel>
      </Tabs>
    </div>
  );
}
