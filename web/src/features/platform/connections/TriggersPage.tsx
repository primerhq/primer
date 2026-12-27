import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import { useListPollMs } from "@/api/event-stream";
import {
  Badge,
  Button,
  FormField,
  Input,
  Select,
  Sheet,
  Skeleton,
  Switch,
} from "@/components/ui";
import { ArrowLeft, Play } from "lucide-react";
import { EntityListPage, useBulkDelete } from "../shared";
import {
  formatClock,
  formatFullDate,
  formatRelativeDate,
} from "@/lib/format-date";
import { notifyError, notifySuccess } from "@/lib/notify";

interface TriggerRow {
  id?: string;
  slug?: string;
  name?: string;
  description?: string | null;
  enabled?: boolean;
  next_fire_at?: string | null;
  last_fired_at?: string | null;
  last_fire_error?: string | null;
  config?: Record<string, unknown>;
}

const KIND_OPTIONS = [
  { value: "scheduled", label: "Scheduled (cron)" },
  { value: "delayed", label: "Delayed (one-off)" },
  { value: "webhook", label: "Webhook" },
  { value: "channel", label: "Channel" },
];

// ---- trigger editor ------------------------------------------------------

function TriggerForm({
  open,
  onClose,
  editing,
}: {
  open: boolean;
  onClose: () => void;
  editing: TriggerRow | null;
}) {
  const queryClient = useQueryClient();
  const [kind, setKind] = useState("scheduled");
  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [enabled, setEnabled] = useState(true);
  // scheduled
  const [cron, setCron] = useState("");
  const [timezone, setTimezone] = useState("UTC");
  const [catchup, setCatchup] = useState("one");
  // delayed
  const [fireAt, setFireAt] = useState("");
  // webhook
  const [hmacSecret, setHmacSecret] = useState("");
  const [interactiveWebhook, setInteractiveWebhook] = useState(false);
  // channel
  const [providerId, setProviderId] = useState("");
  const [channelId, setChannelId] = useState("");
  const [interactiveChannel, setInteractiveChannel] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [seededId, setSeededId] = useState<string | null>(null);
  const currentId = editing?.id ?? null;
  if (open && currentId !== seededId) {
    setSeededId(currentId);
    const cfg = (editing?.config ?? {}) as Record<string, unknown>;
    setKind(typeof cfg.kind === "string" ? cfg.kind : "scheduled");
    setSlug(editing?.slug ?? "");
    setName(editing?.name ?? "");
    setDescription(editing?.description ?? "");
    setEnabled(editing?.enabled ?? true);
    setCron(typeof cfg.cron === "string" ? cfg.cron : "");
    setTimezone(typeof cfg.timezone === "string" ? cfg.timezone : "UTC");
    setCatchup(typeof cfg.catchup === "string" ? cfg.catchup : "one");
    setFireAt(typeof cfg.fire_at === "string" ? cfg.fire_at : "");
    setHmacSecret("");
    setInteractiveWebhook(Boolean(cfg.interactive));
    setProviderId(typeof cfg.provider_id === "string" ? cfg.provider_id : "");
    setChannelId(typeof cfg.channel_id === "string" ? cfg.channel_id : "");
    setError(null);
  }
  if (!open && seededId !== null) setSeededId(null);

  const buildConfig = (): Record<string, unknown> => {
    if (kind === "scheduled") {
      return {
        kind: "scheduled",
        cron: cron.trim(),
        timezone: timezone.trim() || "UTC",
        catchup,
      };
    }
    if (kind === "delayed") {
      return { kind: "delayed", fire_at: fireAt };
    }
    if (kind === "webhook") {
      return {
        // An edit replaces the whole config: what this form does not show, and
        // the signing secret it cannot show, go back as they were served.
        ...editing?.config,
        kind: "webhook",
        token: "",
        ...(hmacSecret.trim() ? { hmac_secret: hmacSecret.trim() } : {}),
        interactive: interactiveWebhook,
      };
    }
    return {
      kind: "channel",
      provider_id: providerId,
      ...(channelId.trim() ? { channel_id: channelId.trim() } : {}),
      interactive: interactiveChannel,
    };
  };

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      if (editing?.id) {
        await apiPut(`/triggers/${encodeURIComponent(editing.id)}`, {
          name: name.trim(),
          description: description.trim() || null,
          enabled,
          config: buildConfig(),
        });
      } else {
        await apiPost("/triggers", {
          slug: slug.trim(),
          name: name.trim(),
          ...(description.trim() ? { description: description.trim() } : {}),
          config: buildConfig(),
          enabled,
        });
      }
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/triggers"],
      });
      notifySuccess(editing?.id ? "Trigger saved" : "Trigger created");
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not save the trigger").message);
    } finally {
      setBusy(false);
    }
  };

  const canSubmit =
    kind === "scheduled"
      ? cron.trim().length > 0
      : kind === "delayed"
        ? fireAt.length > 0
        : kind === "channel"
          ? providerId.length > 0
          : true;

  return (
    <Sheet
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title={editing?.id ? "Edit trigger" : "New trigger"}
      width={480}
    >
      <div className="flex flex-col gap-4">
        {!editing?.id ? (
          <FormField
            label="Slug"
            required
            help="Lowercase id, letters, digits and dashes."
          >
            <Input
              value={slug}
              onChange={(e) => setSlug(e.target.value)}
              placeholder="nightly-report"
            />
          </FormField>
        ) : null}
        <FormField label="Name" required>
          <Input value={name} onChange={(e) => setName(e.target.value)} />
        </FormField>
        <FormField label="Description">
          <Input
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </FormField>
        <FormField
          label="Kind"
          required
          help={editing?.id ? "Kind cannot change after create." : undefined}
        >
          <Select
            aria-label="Trigger kind"
            value={kind}
            onValueChange={setKind}
            options={KIND_OPTIONS}
            disabled={Boolean(editing?.id)}
          />
        </FormField>

        {kind === "scheduled" ? (
          <>
            <FormField
              label="Cron"
              required
              help="Standard cron expression, e.g. 0 9 * * *."
            >
              <Input
                value={cron}
                onChange={(e) => setCron(e.target.value)}
                placeholder="0 9 * * *"
              />
            </FormField>
            <div className="grid grid-cols-2 gap-3">
              <FormField label="Timezone">
                <Input
                  value={timezone}
                  onChange={(e) => setTimezone(e.target.value)}
                />
              </FormField>
              <FormField label="Catch-up">
                <Select
                  aria-label="Catch-up"
                  value={catchup}
                  onValueChange={setCatchup}
                  options={[
                    { value: "one", label: "One missed run" },
                    { value: "all", label: "All missed runs" },
                    { value: "none", label: "None" },
                  ]}
                />
              </FormField>
            </div>
          </>
        ) : null}

        {kind === "delayed" ? (
          <FormField
            label="Fire at"
            required
            help="ISO date and time for the one-off run."
          >
            <Input
              type="datetime-local"
              value={fireAt}
              onChange={(e) => setFireAt(e.target.value)}
            />
          </FormField>
        ) : null}

        {kind === "webhook" ? (
          <>
            <FormField
              label="HMAC secret"
              help={
                editing?.config?.hmac_secret
                  ? "A secret is set. Leave blank to keep it."
                  : "Optional; verifies webhook signatures."
              }
            >
              <Input
                type="password"
                autoComplete="new-password"
                value={hmacSecret}
                onChange={(e) => setHmacSecret(e.target.value)}
              />
            </FormField>
            <div className="flex items-center justify-between gap-3">
              <p className="text-[13px] font-medium text-text">Interactive</p>
              <Switch
                aria-label="Interactive webhook"
                checked={interactiveWebhook}
                onCheckedChange={setInteractiveWebhook}
              />
            </div>
          </>
        ) : null}

        {kind === "channel" ? (
          <>
            <FormField
              label="Provider id"
              required
              help="The channel provider this trigger listens to."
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
              <p className="text-[13px] font-medium text-text">Interactive</p>
              <Switch
                aria-label="Interactive channel"
                checked={interactiveChannel}
                onCheckedChange={setInteractiveChannel}
              />
            </div>
          </>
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
            disabled={
              !canSubmit ||
              name.trim().length === 0 ||
              (!editing?.id && slug.trim().length === 0)
            }
            onClick={submit}
          >
            {editing?.id ? "Save changes" : "Create trigger"}
          </Button>
        </div>
      </div>
    </Sheet>
  );
}

// ---- list ----------------------------------------------------------------

function TriggerList() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [offset, setOffset] = useState(0);
  const limit = 50;
  const page = useQuery({
    queryKey: ["platform", "/triggers"],
    queryFn: ({ signal }) =>
      apiGet<{ items: TriggerRow[]; total: number }>("/triggers", { signal }),
    refetchInterval: useListPollMs("/triggers"),
  });
  const allItems = page.data?.items ?? [];
  const items = allItems.slice(offset, offset + limit);
  const bulkDelete = useBulkDelete("/triggers");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<TriggerRow | null>(null);
  const [firingId, setFiringId] = useState<string | null>(null);

  const toggleEnabled = async (row: TriggerRow, next: boolean) => {
    if (!row.id) return;
    try {
      await apiPut(`/triggers/${encodeURIComponent(row.id)}`, {
        enabled: next,
      });
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/triggers"],
      });
    } catch (err) {
      notifyError(err, "Could not change the trigger");
    }
  };

  const fireNow = async (row: TriggerRow) => {
    if (!row.id) return;
    setFiringId(row.id);
    try {
      await apiPost(`/triggers/${encodeURIComponent(row.id)}/fire_now`, {});
      notifySuccess("Trigger fired");
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/triggers"],
      });
    } catch (err) {
      notifyError(err, "Could not fire the trigger");
    } finally {
      setFiringId(null);
    }
  };

  return (
    <>
      <EntityListPage<TriggerRow>
        title="Triggers"
        noun="triggers"
        singular="trigger"
        total={page.data?.total ?? null}
        items={items}
        getId={(row) => String(row.id ?? "")}
        loading={page.isLoading}
        error={page.error}
        onRetry={() => page.refetch()}
        onNew={() => {
          setEditing(null);
          setFormOpen(true);
        }}
        newLabel="New trigger"
        renderRow={(row) => {
          const kind =
            typeof row.config?.kind === "string" ? row.config.kind : "unknown";
          return (
            <button
              type="button"
              className="flex w-full flex-col gap-0.5 text-left"
              onClick={() =>
                navigate(
                  `/platform/triggers/${encodeURIComponent(String(row.id ?? ""))}`,
                )
              }
            >
              <span className="flex items-center gap-2">
                <span className="text-[14px] font-medium text-text">
                  {row.name || row.slug || row.id}
                </span>
                <Badge tone="neutral">{kind}</Badge>
                {row.enabled ? (
                  <Badge tone="success">enabled</Badge>
                ) : (
                  <Badge tone="neutral">disabled</Badge>
                )}
              </span>
              <span className="text-[13px] text-text-muted">
                {row.next_fire_at
                  ? `next fires ${formatClock(row.next_fire_at)}, `
                  : null}
                <span title={formatFullDate(row.last_fired_at)}>
                  {row.last_fired_at
                    ? `last fired ${formatRelativeDate(row.last_fired_at)}`
                    : "never fired"}
                </span>
              </span>
            </button>
          );
        }}
        rowActions={(row) => (
          <div className="flex items-center gap-1">
            <Switch
              aria-label={`Enable ${row.name || row.id}`}
              checked={Boolean(row.enabled)}
              onCheckedChange={(next) => void toggleEnabled(row, next)}
            />
            <Button
              variant="ghost"
              size="icon"
              aria-label={`Fire ${row.name || row.id} now`}
              busy={firingId === row.id}
              onClick={() => void fireNow(row)}
            >
              <Play aria-hidden="true" size={14} />
            </Button>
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
          </div>
        )}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={limit}
        onPageChange={setOffset}
        emptyHeading="No triggers yet"
        emptyGuidance="A trigger fires an action on a schedule, on a delay, from a webhook, or from a channel."
      />
      <TriggerForm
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

// ---- detail --------------------------------------------------------------

function TriggerDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const trigger = useQuery({
    queryKey: ["platform", "/triggers", id],
    queryFn: ({ signal }) =>
      apiGet<TriggerRow>(`/triggers/${encodeURIComponent(id)}`, { signal }),
  });

  const fireNow = async () => {
    setBusy(true);
    try {
      await apiPost(`/triggers/${encodeURIComponent(id)}/fire_now`, {});
      notifySuccess("Trigger fired");
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/triggers"],
      });
    } catch (err) {
      notifyError(err, "Could not fire the trigger");
    } finally {
      setBusy(false);
    }
  };

  if (trigger.isLoading) {
    return (
      <div className="flex flex-col gap-3">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  const row = trigger.data;
  const kind =
    typeof row?.config?.kind === "string" ? row.config.kind : "unknown";

  return (
    <div className="flex max-w-[70ch] flex-col gap-4">
      <div className="flex items-center gap-3">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => navigate("/platform/triggers")}
        >
          <ArrowLeft aria-hidden="true" size={15} />
          Triggers
        </Button>
        <h1 className="text-[18px] font-semibold text-text">
          {row?.name || id}
        </h1>
        <Badge tone="neutral">{kind}</Badge>
      </div>
      {trigger.error ? (
        <p role="alert" className="text-[13px] text-danger">
          {readRefusal(trigger.error, "Could not load the trigger").message}
        </p>
      ) : null}
      <dl className="flex flex-col gap-2 rounded-lg border border-border-subtle bg-bg-elev p-4">
        <div className="flex justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Slug</dt>
          <dd className="text-[14px] text-text">{row?.slug}</dd>
        </div>
        <div className="flex justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Enabled</dt>
          <dd className="text-[14px] text-text">
            {row?.enabled ? "yes" : "no"}
          </dd>
        </div>
        {row?.next_fire_at ? (
          <div className="flex justify-between gap-4">
            <dt className="text-[13px] text-text-muted">Next fire</dt>
            <dd className="tabular-nums text-[14px] text-text">
              {formatFullDate(row.next_fire_at)}
            </dd>
          </div>
        ) : null}
        <div className="flex justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Last fired</dt>
          <dd className="tabular-nums text-[14px] text-text">
            {formatFullDate(row?.last_fired_at) || "never"}
          </dd>
        </div>
        {row?.last_fire_error ? (
          <div className="flex justify-between gap-4">
            <dt className="text-[13px] text-text-muted">Last error</dt>
            <dd className="text-[14px] text-danger">{row.last_fire_error}</dd>
          </div>
        ) : null}
      </dl>
      <div>
        <Button variant="primary" busy={busy} onClick={fireNow}>
          <Play aria-hidden="true" size={14} />
          Test fire
        </Button>
      </div>
    </div>
  );
}

export function TriggersPage() {
  const location = useLocation();
  const id =
    location.pathname.replace(/^\/platform\/triggers\/?/, "").split("/")[0] ??
    "";
  if (id) return <TriggerDetail id={id} />;
  return <TriggerList />;
}
