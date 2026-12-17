import { useCallback, useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { apiDelete, apiGet, apiPost, readRefusal } from "@/api/client";
import {
  Badge,
  Button,
  Dialog,
  FormField,
  Input,
  Select,
  Skeleton,
  Switch,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
} from "@/components/ui";
import { ChevronDown, ChevronRight } from "lucide-react";
import { EntityListPage, useEntityPage } from "@/features/platform/shared";
import { notifyError, notifySuccess } from "@/lib/notify";

interface EventRow {
  id?: number;
  event_type?: string;
  occurred_at?: string;
  actor?: string;
  entity_kind?: string | null;
  entity_id?: string | null;
  workspace_id?: string | null;
  session_id?: string | null;
  payload?: Record<string, unknown>;
}

interface EventListResponse {
  items?: EventRow[];
  max_id?: number;
  next_before_id?: number | null;
}

interface SubRow {
  id?: string;
  description?: string;
  filter?: { event_types?: string[] } | null;
  sink?: { kind?: string } | null;
  paused?: boolean;
  managed_by?: string | null;
}

// ---- event log -----------------------------------------------------------

function EventLogTab() {
  const [eventTypeInput, setEventTypeInput] = useState("");
  const [workspaceInput, setWorkspaceInput] = useState("");
  const [applied, setApplied] = useState({ eventType: "", workspaceId: "" });
  const [live, setLive] = useState(false);
  const [rows, setRows] = useState<EventRow[]>([]);
  const [olderCursor, setOlderCursor] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());

  const filterQuery = [
    applied.eventType
      ? `&event_type=${encodeURIComponent(applied.eventType)}`
      : "",
    applied.workspaceId
      ? `&workspace_id=${encodeURIComponent(applied.workspaceId)}`
      : "",
  ].join("");

  const loadNewest = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      // Probe the log's head, then read the newest window backwards from it.
      const probe = await apiGet<EventListResponse>(
        `/v1/events?limit=1${filterQuery}`,
      );
      const head = probe.max_id ?? 0;
      const page = await apiGet<EventListResponse>(
        `/v1/events?before_id=${head + 1}&limit=100${filterQuery}`,
      );
      setRows(page.items ?? []);
      setOlderCursor(page.next_before_id ?? null);
    } catch (err) {
      setError(readRefusal(err, "Could not load events").message);
    } finally {
      setLoading(false);
    }
  }, [filterQuery]);

  useEffect(() => {
    void loadNewest();
  }, [loadNewest]);

  // Live mode refreshes the newest window on a short interval.
  useEffect(() => {
    if (!live) return;
    const timer = setInterval(() => void loadNewest(), 5_000);
    return () => clearInterval(timer);
  }, [live, loadNewest]);

  const loadOlder = async () => {
    if (olderCursor == null) return;
    setLoading(true);
    setError(null);
    try {
      const page = await apiGet<EventListResponse>(
        `/v1/events?before_id=${olderCursor}&limit=100${filterQuery}`,
      );
      setRows((prev) => [...prev, ...(page.items ?? [])]);
      setOlderCursor(page.next_before_id ?? null);
    } catch (err) {
      setError(readRefusal(err, "Could not load older events").message);
    } finally {
      setLoading(false);
    }
  };

  const applyFilters = () => {
    setApplied({
      eventType: eventTypeInput.trim(),
      workspaceId: workspaceInput.trim(),
    });
  };

  const toggleExpand = (id: number) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap items-end gap-2">
        <FormField label="Event type" className="w-48">
          <Input
            value={eventTypeInput}
            onChange={(e) => setEventTypeInput(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && applyFilters()}
            placeholder="agent.*"
          />
        </FormField>
        <FormField label="Workspace" className="w-48">
          <Input
            value={workspaceInput}
            onChange={(e) => setWorkspaceInput(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && applyFilters()}
          />
        </FormField>
        <Button variant="secondary" onClick={applyFilters}>
          Filter
        </Button>
        <div className="ml-auto flex items-center gap-2">
          <span className="text-[13px] text-text-muted">Live</span>
          <Switch
            aria-label="Live updates"
            checked={live}
            onCheckedChange={setLive}
          />
        </div>
      </div>

      {error ? (
        <p role="alert" className="text-[13px] text-danger">
          {error}
        </p>
      ) : null}

      {loading && rows.length === 0 ? (
        <div className="flex flex-col gap-2">
          {Array.from({ length: 5 }).map((_, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: fixed skeleton rows
            <Skeleton key={`sk-${i}`} className="h-10 w-full" />
          ))}
        </div>
      ) : rows.length === 0 ? (
        <p className="text-[13px] text-text-muted">
          No events match these filters.
        </p>
      ) : (
        <ul aria-label="Events" className="flex flex-col gap-1">
          {rows.map((ev) => {
            const id = Number(ev.id ?? 0);
            const isOpen = expanded.has(id);
            return (
              <li
                key={id}
                className="rounded-md border border-border-subtle bg-bg-1"
              >
                <button
                  type="button"
                  className="flex w-full items-center gap-2 px-3 py-2 text-left"
                  onClick={() => toggleExpand(id)}
                  aria-expanded={isOpen}
                >
                  {isOpen ? (
                    <ChevronDown aria-hidden="true" size={14} />
                  ) : (
                    <ChevronRight aria-hidden="true" size={14} />
                  )}
                  <span className="tabular-nums text-[12px] text-text-muted">
                    {ev.id}
                  </span>
                  <span className="text-[13px] text-text">{ev.event_type}</span>
                  {ev.entity_kind ? (
                    <span className="text-[12px] text-text-muted">
                      {ev.entity_kind}
                      {ev.entity_id ? ` ${ev.entity_id}` : ""}
                    </span>
                  ) : null}
                  <span className="tabular-nums ml-auto text-[12px] text-text-muted">
                    {ev.occurred_at}
                  </span>
                </button>
                {isOpen ? (
                  <pre className="overflow-x-auto border-t border-border-subtle px-3 py-2 text-[12px] text-text-secondary">
                    {JSON.stringify(ev.payload ?? {}, null, 2)}
                  </pre>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}

      {olderCursor != null ? (
        <div>
          <Button
            variant="secondary"
            size="sm"
            busy={loading}
            onClick={loadOlder}
          >
            Load older
          </Button>
        </div>
      ) : null}
    </div>
  );
}

// ---- subscriptions -------------------------------------------------------

function SubscriptionsTab() {
  const queryClient = useQueryClient();
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<SubRow>({ path: "/event_subscriptions", offset });
  const [createOpen, setCreateOpen] = useState(false);

  const setPaused = async (row: SubRow, paused: boolean) => {
    try {
      await apiPost(
        `/event_subscriptions/${encodeURIComponent(String(row.id ?? ""))}/paused`,
        { paused },
      );
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/event_subscriptions"],
      });
    } catch (err) {
      notifyError(err, "Could not change the subscription");
    }
  };

  const deleteSub = async (ids: string[]) => {
    for (const id of ids) {
      const row = (page.data?.items ?? []).find(
        (s) => String(s.id ?? "") === id,
      );
      if (row?.managed_by === "system") {
        throw new Error(
          `Subscription ${id} is system-managed and cannot be deleted.`,
        );
      }
    }
    await Promise.all(
      ids.map((id) =>
        apiDelete(`/event_subscriptions/${encodeURIComponent(id)}`),
      ),
    );
    await queryClient.invalidateQueries({
      queryKey: ["platform", "/event_subscriptions"],
    });
  };

  return (
    <>
      <EntityListPage<SubRow>
        title="Event subscriptions"
        noun="subscriptions"
        singular="subscription"
        total={page.data?.total ?? null}
        items={page.data?.items ?? []}
        getId={(row) => String(row.id ?? "")}
        loading={page.isLoading}
        error={page.error}
        onRetry={() => page.refetch()}
        onNew={() => setCreateOpen(true)}
        newLabel="New subscription"
        renderRow={(row) => (
          <div className="flex w-full flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span className="text-[14px] font-medium text-text">
                {row.description || row.id}
              </span>
              {row.managed_by === "system" ? (
                <Badge tone="neutral">system-managed</Badge>
              ) : null}
              {row.paused ? (
                <Badge tone="warn">paused</Badge>
              ) : (
                <Badge tone="success">active</Badge>
              )}
            </span>
            <span className="text-[13px] text-text-muted">
              {row.sink?.kind ?? "sink"}
              {row.filter?.event_types?.length
                ? ` - ${row.filter.event_types.join(", ")}`
                : ""}
            </span>
          </div>
        )}
        rowActions={(row) => (
          <Switch
            aria-label={`Pause ${row.description || row.id}`}
            checked={!row.paused}
            onCheckedChange={(next) => void setPaused(row, !next)}
          />
        )}
        isSelectable={(row) => row.managed_by !== "system"}
        onDeleteSelected={deleteSub}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No event subscriptions yet"
        emptyGuidance="A subscription routes matching platform events to a sink."
      />
      <CreateSubscriptionDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
      />
    </>
  );
}

function CreateSubscriptionDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [description, setDescription] = useState("");
  const [eventTypes, setEventTypes] = useState("");
  const [sinkKind, setSinkKind] = useState("log");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      await apiPost("/event_subscriptions", {
        description: description.trim(),
        ...(eventTypes.trim()
          ? {
              filter: {
                event_types: eventTypes
                  .split(",")
                  .map((s) => s.trim())
                  .filter(Boolean),
              },
            }
          : {}),
        sink: { kind: sinkKind },
        paused: false,
      });
      notifySuccess("Subscription created");
      setDescription("");
      setEventTypes("");
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/event_subscriptions"],
      });
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not create the subscription").message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => !next && onClose()}
      title="New subscription"
    >
      <div className="flex flex-col gap-4">
        <FormField label="Description" required>
          <Input
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </FormField>
        <FormField
          label="Event types"
          help="Comma-separated globs; blank matches all."
        >
          <Input
            value={eventTypes}
            onChange={(e) => setEventTypes(e.target.value)}
            placeholder="agent.*"
          />
        </FormField>
        <FormField label="Sink">
          <Select
            aria-label="Sink"
            value={sinkKind}
            onValueChange={setSinkKind}
            options={[
              { value: "log", label: "Log (one line per event)" },
              { value: "converge", label: "Converge (update the entity page)" },
              { value: "flip", label: "Flip (wake parked sessions)" },
            ]}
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
            disabled={!description.trim()}
            onClick={submit}
          >
            Create subscription
          </Button>
        </div>
      </div>
    </Dialog>
  );
}

export function ActivityPage() {
  const [tab, setTab] = useState("events");
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <h1 className="text-[18px] font-semibold text-text">Activity</h1>
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="events">Event log</Tab>
          <Tab value="subscriptions">Subscriptions</Tab>
        </TabsList>
        <TabPanel value="events">
          <EventLogTab />
        </TabPanel>
        <TabPanel value="subscriptions">
          <SubscriptionsTab />
        </TabPanel>
      </Tabs>
    </div>
  );
}
