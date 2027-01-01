import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPost } from "@/api/client";
import { UNANNOUNCED_POLL_MS, useFallbackPollMs } from "@/api/event-stream";
import { Badge, Button, Skeleton } from "@/components/ui";
import { relativeTime } from "@/lib/time";
import { notifyError, notifySuccess } from "@/lib/notify";
import { ConfirmDialog } from "@/features/platform/shared";
import { useAuth } from "@/features/auth/useAuth";
import type { StoredSecrets } from "./StoredSecretsNotice";

interface HealthStatus {
  status?: string;
  version?: string;
  post_quantum_tls?: boolean;
  worker_pool?: { in_flight?: number | null; capacity?: number | null };
}

interface WorkerRow {
  id?: string;
  host?: string;
  pid?: number;
  label?: string | null;
  capacity?: number;
  status?: string;
  in_flight?: number | null;
  last_heartbeat?: string;
}

interface PendingYield {
  kind?: string;
}

// One per-lane task counter row from GET /workers/stats.
interface WorkerStatsRow {
  worker?: string;
  kind?: string;
  status?: string;
  tasks?: number;
  duration_sum_seconds?: number;
  duration_count?: number;
}

// One link the installation stores its data behind, as GET /setup/protection
// reports it. ``encrypted`` is null when the server cannot tell yet.
interface LinkStatus {
  name: string;
  kind: "postgres" | "docker" | "process";
  encrypted: boolean | null;
  verified: boolean;
}

interface Protection {
  links: LinkStatus[];
  stored_secrets?: StoredSecrets | null;
}

// One row of the Protection card: the badge text and tone for a link's state.
function linkState(link: LinkStatus): {
  text: string;
  tone: "success" | "warn" | "neutral";
} {
  if (link.encrypted === null) return { text: "Not known", tone: "neutral" };
  if (!link.encrypted) return { text: "Not encrypted", tone: "warn" };
  return link.verified
    ? { text: "Encrypted, certificate checked", tone: "success" }
    : { text: "Encrypted", tone: "success" };
}

interface SetupState {
  complete?: boolean;
  missing?: string[];
  predicates?: Array<{
    key?: string;
    label?: string;
    ok?: boolean;
    detail?: string | null;
  }>;
}

const WORKER_TONE: Record<string, "success" | "warn" | "danger" | "neutral"> = {
  active: "success",
  draining: "warn",
  dead: "danger",
};

// Mean task duration across the lanes, in milliseconds, as a readable
// string. Lanes without a completed task contribute nothing.
function meanDuration(rows: WorkerStatsRow[]): string {
  let total = 0;
  let count = 0;
  for (const row of rows) {
    if (typeof row.duration_count === "number" && row.duration_count > 0) {
      total += row.duration_sum_seconds ?? 0;
      count += row.duration_count;
    }
  }
  if (count === 0) return "-";
  const ms = (total / count) * 1000;
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${ms.toFixed(0)} ms`;
}

// The admin-only Protection card: the stored secrets, then one row per data
// link the installation stores its data behind. Hidden while loading, on
// failure, for a non-admin, or when the answer carries neither.
function ProtectionCard({ isAdmin }: { isAdmin: boolean }) {
  const protection = useQuery({
    queryKey: ["system", "protection"],
    queryFn: ({ signal }) =>
      apiGet<Protection>("/setup/protection", { signal }),
    enabled: isAdmin,
  });
  const links = protection.data?.links ?? [];
  const secrets = protection.data?.stored_secrets;
  if (
    !isAdmin ||
    protection.isLoading ||
    protection.isError ||
    (links.length === 0 && !secrets)
  ) {
    return null;
  }
  return (
    <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
      <h2 className="text-[15px] font-semibold text-text">Protection</h2>
      <ul className="mt-3 flex flex-col gap-2">
        {secrets ? (
          <li className="flex items-center justify-between gap-3 text-[13px]">
            <span className="min-w-0 text-text">
              Stored secrets
              {secrets.old_key_can_go ? (
                <span className="block text-[12px] text-text-muted">
                  The old encryption key can be removed. If a primer process
                  still ran with it, stop that one and restart this one first.
                </span>
              ) : null}
            </span>
            <Badge tone={secrets.encrypted ? "success" : "warn"}>
              {secrets.encrypted ? "Encrypted" : "Not encrypted"}
            </Badge>
          </li>
        ) : null}
        {links.map((link) => {
          const state = linkState(link);
          return (
            <li
              key={`${link.kind}:${link.name}`}
              className="flex items-center justify-between gap-3 text-[13px]"
            >
              <span className="min-w-0 break-words font-mono text-[12px] text-text">
                {link.name}
              </span>
              <Badge tone={state.tone}>{state.text}</Badge>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export function DashboardPage() {
  const queryClient = useQueryClient();
  const { isAdmin } = useAuth();
  // The server announces no worker or health changes, so a live stream still polls.
  const pollMs = useFallbackPollMs(10_000) || UNANNOUNCED_POLL_MS;

  const health = useQuery({
    queryKey: ["system", "health"],
    queryFn: ({ signal }) => apiGet<HealthStatus>("/health", { signal }),
    refetchInterval: pollMs,
  });
  const workers = useQuery({
    queryKey: ["system", "workers"],
    queryFn: ({ signal }) =>
      apiGet<{ items: WorkerRow[] }>("/workers", { signal }),
    refetchInterval: pollMs,
  });
  const pending = useQuery({
    queryKey: ["system", "pending-yields"],
    queryFn: ({ signal }) =>
      apiGet<{ items: PendingYield[] }>("/yields/pending", { signal }),
    refetchInterval: pollMs,
  });
  const setup = useQuery({
    queryKey: ["system", "setup-state"],
    queryFn: ({ signal }) => apiGet<SetupState>("/setup/state", { signal }),
    // Read-only on load: never refetch on window focus, only on demand.
    refetchOnWindowFocus: false,
  });
  // Fleet telemetry: per-lane task counters. A deployment without the
  // route (an older server, or a read refusal) answers 404/500: the cards
  // stay silent instead of failing the page.
  const workerStats = useQuery({
    queryKey: ["system", "workers-stats"],
    queryFn: ({ signal }) =>
      apiGet<{ items: WorkerStatsRow[] }>("/workers/stats", { signal }),
    retry: false,
    refetchInterval: pollMs,
  });

  const workerItems = workers.data?.items ?? [];
  const liveWorkers = workerItems.filter((w) => w.status !== "dead");
  const activeSessions = liveWorkers.reduce(
    (sum, w) => sum + (typeof w.in_flight === "number" ? w.in_flight : 0),
    0,
  );
  const pendingApprovals = (pending.data?.items ?? []).filter(
    (item) => item.kind === "approval",
  ).length;

  // Fleet telemetry from /workers/stats: total tasks, in-flight, capacity.
  const statsRows = workerStats.data?.items ?? [];
  const totalTasks = statsRows.reduce((sum, row) => sum + (row.tasks ?? 0), 0);
  const capacity = liveWorkers.reduce(
    (sum, w) => sum + (typeof w.capacity === "number" ? w.capacity : 0),
    0,
  );

  const [drainBusyId, setDrainBusyId] = useState<string | null>(null);
  const [removeOpen, setRemoveOpen] = useState(false);
  const [removeBusy, setRemoveBusy] = useState(false);
  const [seedOpen, setSeedOpen] = useState(false);
  const [seedBusy, setSeedBusy] = useState(false);

  const drain = async (workerId: string) => {
    setDrainBusyId(workerId);
    try {
      await apiPost(`/workers/${encodeURIComponent(workerId)}/drain`);
      notifySuccess("Worker draining");
      await queryClient.invalidateQueries({ queryKey: ["system", "workers"] });
    } catch (err) {
      notifyError(err, "Could not drain the worker");
    } finally {
      setDrainBusyId(null);
    }
  };

  const removeOffline = async () => {
    setRemoveBusy(true);
    try {
      const res = await apiPost<{ removed?: number }>("/workers/purge_dead");
      notifySuccess(
        `Removed ${res.removed ?? 0} offline ${res.removed === 1 ? "worker" : "workers"}`,
      );
      setRemoveOpen(false);
      await queryClient.invalidateQueries({ queryKey: ["system", "workers"] });
    } catch (err) {
      notifyError(err, "Could not remove offline workers");
    } finally {
      setRemoveBusy(false);
    }
  };

  const seedDefaults = async () => {
    setSeedBusy(true);
    try {
      await apiPost("/setup/seed");
      notifySuccess("Seeded default workspace");
      setSeedOpen(false);
      await queryClient.invalidateQueries({
        queryKey: ["system", "setup-state"],
      });
    } catch (err) {
      notifyError(err, "Could not seed defaults");
    } finally {
      setSeedBusy(false);
    }
  };

  const stats: Array<{ label: string; value: string }> = [
    { label: "Server status", value: health.data?.status ?? "-" },
    { label: "Active sessions", value: String(activeSessions) },
    { label: "Online workers", value: String(liveWorkers.length) },
    { label: "Pending approvals", value: String(pendingApprovals) },
  ];

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-6">
      <div>
        <h1 className="text-[18px] font-semibold text-text">Dashboard</h1>
        <p className="mt-1 text-[14px] text-text-secondary">
          Installation health at a glance.
        </p>
      </div>

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        {stats.map((stat) => (
          <div
            key={stat.label}
            className="rounded-lg border border-border-subtle bg-bg-elev p-4"
          >
            <p className="text-[12px] uppercase tracking-wide text-text-muted">
              {stat.label}
            </p>
            <p className="tabular-nums mt-1 text-[22px] font-semibold text-text">
              {stat.value}
            </p>
          </div>
        ))}
      </div>

      {workerStats.isLoading || statsRows.length > 0 ? (
        <div
          // The cards arrive with the /workers/stats read: below the sm
          // breakpoint they reserve their three-card height from first
          // paint, so their arrival shifts nothing (the gate's CLS check).
          className="grid min-h-[336px] grid-cols-1 gap-3 sm:min-h-0 sm:grid-cols-3"
          data-testid="fleet-telemetry"
        >
          <div className="rounded-lg border border-border-subtle bg-bg-elev p-4 shadow-[inset_0_1px_0_oklch(1_0_0/0.06)]">
            <p className="text-[12px] uppercase tracking-wide text-text-muted">
              Fleet tasks
            </p>
            <p className="mt-1 font-mono text-[18px] tabular-nums text-text">
              {totalTasks.toLocaleString()}
            </p>
          </div>
          <div className="rounded-lg border border-border-subtle bg-bg-elev p-4 shadow-[inset_0_1px_0_oklch(1_0_0/0.06)]">
            <p className="text-[12px] uppercase tracking-wide text-text-muted">
              In flight
            </p>
            <p className="mt-1 font-mono text-[18px] tabular-nums text-text">
              {activeSessions} / {capacity || "?"}
            </p>
          </div>
          <div className="rounded-lg border border-border-subtle bg-bg-elev p-4 shadow-[inset_0_1px_0_oklch(1_0_0/0.06)]">
            <p className="text-[12px] uppercase tracking-wide text-text-muted">
              Mean task duration
            </p>
            <p className="mt-1 font-mono text-[18px] tabular-nums text-text">
              {meanDuration(statsRows)}
            </p>
          </div>
        </div>
      ) : null}

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 className="text-[15px] font-semibold text-text">Worker fleet</h2>
          <Button
            variant="secondary"
            size="sm"
            disabled={!isAdmin || liveWorkers.length === workerItems.length}
            onClick={() => setRemoveOpen(true)}
          >
            Remove offline workers
          </Button>
        </div>
        {workers.isLoading ? (
          <Skeleton className="mt-3 h-24 w-full" />
        ) : workerItems.length === 0 ? (
          <p className="mt-3 text-[13px] text-text-muted">
            No workers registered.
          </p>
        ) : (
          <div className="mt-3 overflow-x-auto">
            <table className="w-full text-left text-[13px]">
              <thead>
                <tr className="text-text-muted">
                  <th className="pb-2 font-medium">Worker</th>
                  <th className="pb-2 font-medium">Status</th>
                  <th className="pb-2 font-medium">In flight</th>
                  <th className="pb-2 font-medium">Heartbeat</th>
                  <th className="pb-2 font-medium">Actions</th>
                </tr>
              </thead>
              <tbody>
                {workerItems.map((w) => (
                  <tr
                    key={String(w.id ?? "")}
                    className="border-t border-border-subtle"
                  >
                    <td className="py-2 font-mono text-[12px] text-text">
                      {w.label || w.id}
                      {w.pid != null ? (
                        <span className="ml-1 text-text-muted">
                          pid {w.pid}
                        </span>
                      ) : null}
                    </td>
                    <td className="py-2">
                      <Badge tone={WORKER_TONE[w.status ?? ""] ?? "neutral"}>
                        {w.status}
                      </Badge>
                    </td>
                    <td className="tabular-nums py-2 text-text">
                      {typeof w.in_flight === "number" ? w.in_flight : "?"}
                    </td>
                    <td className="tabular-nums py-2 text-text-muted">
                      {relativeTime(w.last_heartbeat)}
                    </td>
                    <td className="py-2">
                      <Button
                        variant="ghost"
                        size="sm"
                        disabled={w.status === "dead"}
                        busy={drainBusyId === w.id}
                        onClick={() => void drain(String(w.id ?? ""))}
                      >
                        Drain
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 className="text-[15px] font-semibold text-text">Setup health</h2>
          <div className="flex gap-2">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => void setup.refetch()}
            >
              Refresh check
            </Button>
            {isAdmin ? (
              <Button
                variant="primary"
                size="sm"
                onClick={() => setSeedOpen(true)}
              >
                Seed defaults
              </Button>
            ) : null}
          </div>
        </div>
        {setup.isLoading ? (
          <Skeleton className="mt-3 h-16 w-full" />
        ) : setup.data?.complete ? (
          <p className="mt-3 text-[13px] text-success">
            All setup checks pass.
          </p>
        ) : (
          <div className="mt-3">
            <p className="text-[13px] text-warn">
              {setup.data?.missing?.length ?? 0} setup checks need attention.
            </p>
            <ul className="mt-2 flex flex-col gap-1">
              {(setup.data?.predicates ?? []).map((p) => (
                <li
                  key={String(p.key ?? "")}
                  className="flex items-center gap-2 text-[13px]"
                >
                  <Badge tone={p.ok ? "success" : "danger"}>
                    {p.ok ? "ok" : "fail"}
                  </Badge>
                  <span className="text-text">{p.label || p.key}</span>
                  {!p.ok && p.detail ? (
                    <span className="text-text-muted">{p.detail}</span>
                  ) : null}
                </li>
              ))}
            </ul>
          </div>
        )}
        {health.data ? (
          <p className="mt-3 text-[13px] text-text-muted">
            {health.data.post_quantum_tls
              ? "Primer's TLS library offers a post-quantum key exchange."
              : "Primer's TLS library offers no post-quantum key exchange: it is an OpenSSL older than 3.5."}
          </p>
        ) : null}
      </section>

      <ProtectionCard isAdmin={isAdmin} />

      <ConfirmDialog
        open={removeOpen}
        onOpenChange={setRemoveOpen}
        title="Remove offline workers?"
        description="This removes every worker that has stopped sending heartbeats. Active and draining workers are untouched."
        confirmLabel="Remove offline"
        busy={removeBusy}
        onConfirm={removeOffline}
      />
      <ConfirmDialog
        open={seedOpen}
        onOpenChange={setSeedOpen}
        title="Seed default workspace?"
        description="This idempotently ensures the seeded defaults exist. It will not overwrite your changes."
        confirmLabel="Seed defaults"
        busy={seedBusy}
        onConfirm={seedDefaults}
      />
    </div>
  );
}
