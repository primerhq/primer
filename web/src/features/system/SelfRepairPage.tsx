import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPut, apiPost } from "@/api/client";
import { UNANNOUNCED_POLL_MS } from "@/api/event-stream";
import { Badge, Button, FormField, Select, Skeleton } from "@/components/ui";
import { ConfirmDialog } from "@/features/platform/shared";
import { notifyError, notifySuccess } from "@/lib/notify";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";

interface InstallationFacts {
  version?: string;
  python?: string;
  shape?: string;
  package_root?: string;
  git_commit?: string | null;
  git_dirty?: boolean | null;
  upstream_repo?: string;
  clone_ref?: string | null;
  log_destination?: string;
  tracing_export?: string | null;
  metrics_path?: string;
  storage_kind?: string;
  data_dir?: string;
}

interface LastRestart {
  requested_at?: string;
  reason?: string;
  pid?: number;
}

interface SelfRepairStatus {
  installation?: InstallationFacts;
  last_restart?: LastRestart | null;
}

interface PatchRow {
  id?: string;
  created_at?: string;
  version?: string;
  state?: string;
  session_id?: string | null;
}

const PATCH_TONE: Record<string, "success" | "warn" | "neutral"> = {
  live: "success",
  stale: "warn",
  reverted: "neutral",
};

export function SelfRepairPage() {
  const queryClient = useQueryClient();
  const status = useQuery({
    queryKey: ["system", "self-repair-status"],
    queryFn: ({ signal }) =>
      apiGet<SelfRepairStatus>("/self_repair/status", { signal }),
  });
  const patches = useQuery({
    queryKey: ["system", "self-repair-patches"],
    queryFn: ({ signal }) =>
      apiGet<{ patches?: PatchRow[] }>("/self_repair/patches", { signal }),
    refetchInterval: UNANNOUNCED_POLL_MS,
  });
  const preference = useQuery({
    queryKey: ["system", "self-repair-preference"],
    queryFn: ({ signal }) =>
      apiGet<{ remote_action?: string }>("/self_repair/preference", { signal }),
  });

  const [action, setAction] = useState("ask");
  const [seeded, setSeeded] = useState(false);
  const [prefBusy, setPrefBusy] = useState(false);
  const [revertTarget, setRevertTarget] = useState<PatchRow | null>(null);
  const [revertBusy, setRevertBusy] = useState(false);

  if (preference.data && !seeded) {
    setSeeded(true);
    setAction(preference.data.remote_action ?? "ask");
  }

  const prefDirty =
    preference.data != null &&
    action !== (preference.data.remote_action ?? "ask");

  const savePref = async () => {
    setPrefBusy(true);
    try {
      await apiPut("/self_repair/preference", { remote_action: action });
      notifySuccess("Preference saved");
      await queryClient.invalidateQueries({
        queryKey: ["system", "self-repair-preference"],
      });
      setSeeded(false);
    } catch (err) {
      notifyError(err, "Could not save the preference");
    } finally {
      setPrefBusy(false);
    }
  };

  const revertPatch = async () => {
    if (!revertTarget?.id) return;
    setRevertBusy(true);
    try {
      await apiPost(
        `/self_repair/patches/${encodeURIComponent(revertTarget.id)}/revert`,
      );
      notifySuccess("Patch reverted");
      setRevertTarget(null);
      await queryClient.invalidateQueries({
        queryKey: ["system", "self-repair-patches"],
      });
    } catch (err) {
      notifyError(err, "Could not revert the patch");
    } finally {
      setRevertBusy(false);
    }
  };

  const facts = status.data?.installation;

  return (
    <div className="flex max-w-[70ch] flex-col gap-5">
      <div>
        <h1 className="text-[18px] font-semibold text-text">Self-repair</h1>
        <p className="mt-1 text-[14px] text-text-secondary">
          Installation facts, applied patches, and the remote-action preference.
        </p>
      </div>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <h2 className="text-[15px] font-semibold text-text">Installation</h2>
        {status.isLoading ? (
          <Skeleton className="mt-3 h-32 w-full" />
        ) : facts ? (
          <dl className="mt-3 grid grid-cols-2 gap-3">
            <Fact label="Version" value={facts.version} />
            <Fact label="Python" value={facts.python} />
            <Fact label="Shape" value={facts.shape} />
            <Fact label="Storage" value={facts.storage_kind} />
            <Fact label="Data dir" value={facts.data_dir} />
            <Fact
              label="Git commit"
              value={
                facts.git_commit
                  ? `${facts.git_commit.slice(0, 8)}${facts.git_dirty ? " (dirty)" : ""}`
                  : null
              }
            />
          </dl>
        ) : (
          <p className="mt-3 text-[13px] text-text-muted">
            No installation facts available.
          </p>
        )}
        {status.data?.last_restart ? (
          <p className="tabular-nums mt-3 text-[13px] text-text-muted">
            Last restart requested {status.data.last_restart.requested_at}
            {status.data.last_restart.reason
              ? ` (${status.data.last_restart.reason})`
              : ""}
          </p>
        ) : null}
      </section>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <h2 className="text-[15px] font-semibold text-text">Remote action</h2>
        <p className="mt-1 text-[13px] text-text-secondary">
          What the self-repair loop does once a fix is ready to ship upstream.
        </p>
        <div className="mt-3 max-w-[40ch]">
          <FormField label="Preference">
            <Select
              aria-label="Remote action preference"
              value={action}
              onValueChange={setAction}
              options={[
                { value: "ask", label: "Ask" },
                { value: "fork_pull_request", label: "Fork pull request" },
                { value: "issue", label: "Issue" },
                { value: "none", label: "None" },
              ]}
            />
          </FormField>
        </div>
        <div className="mt-3 flex items-center gap-2">
          {prefDirty ? <Badge tone="warn">Unsaved changes</Badge> : null}
          <Button
            variant="primary"
            size="sm"
            busy={prefBusy}
            disabled={!prefDirty}
            onClick={savePref}
          >
            Save
          </Button>
        </div>
      </section>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <h2 className="text-[15px] font-semibold text-text">Patch history</h2>
        {patches.isLoading ? (
          <Skeleton className="mt-3 h-24 w-full" />
        ) : (patches.data?.patches ?? []).length === 0 ? (
          <p className="mt-3 text-[13px] text-text-muted">
            No patches applied.
          </p>
        ) : (
          <ul aria-label="Patches" className="mt-3 flex flex-col gap-1">
            {(patches.data?.patches ?? []).map((patch) => (
              <li
                key={String(patch.id ?? "")}
                className="flex items-center gap-3 rounded-md border border-border-subtle bg-bg-1 px-3 py-2"
              >
                <div className="min-w-0 flex-1">
                  <span className="flex items-center gap-2">
                    <span className="font-mono text-[12px] text-text">
                      {patch.id}
                    </span>
                    <Badge tone={PATCH_TONE[patch.state ?? ""] ?? "neutral"}>
                      {patch.state}
                    </Badge>
                  </span>
                  <span className="tabular-nums text-[13px] text-text-muted">
                    {patch.version} -{" "}
                    <span title={formatFullDate(patch.created_at)}>
                      {formatRelativeDate(patch.created_at)}
                    </span>
                  </span>
                </div>
                {patch.state === "live" ? (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => setRevertTarget(patch)}
                  >
                    Revert
                  </Button>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </section>

      <ConfirmDialog
        open={revertTarget != null}
        onOpenChange={(next) => {
          if (!next) setRevertTarget(null);
        }}
        title="Revert patch?"
        description="This restores the patched files to their pre-patch state."
        confirmLabel="Revert"
        busy={revertBusy}
        onConfirm={revertPatch}
      />
    </div>
  );
}

function Fact({ label, value }: { label: string; value?: string | null }) {
  return (
    <div>
      <dt className="text-[12px] uppercase tracking-wide text-text-muted">
        {label}
      </dt>
      <dd className="text-[14px] text-text">{value ?? "-"}</dd>
    </div>
  );
}
