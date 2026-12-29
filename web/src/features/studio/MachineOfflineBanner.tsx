import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { ApiError, apiDelete, apiGet, MACHINE_OFFLINE } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { Workspace } from "@/api/types";
import { Banner, Button } from "@/components/ui";
import { useStoredFilesUsage } from "@/features/platform/files/use-stored-files";
import { ConfirmDialog } from "@/features/platform/shared/ConfirmDialog";
import { useProviderChoices } from "@/features/platform/shared/use-provider-choices";
import { formatClock } from "@/lib/format-date";
import { usePreferences } from "@/stores/preferences";
import { useWorkspaces } from "./use-workspaces";

// How often the machine is asked again while the studio is in view.
const ASK_AGAIN_MS = 30_000;

interface Offline {
  machine: string;
  lastSeen: string | null;
  // Set when the machine is connected but cannot do it now (Docker stopped).
  reason: string | null;
}

// Asks the workspace for its files, which only its machine can answer. An
// offline machine is this query's data, not its error, so the notice stays up
// while the question is asked again.
async function askMachine(
  workspaceId: string,
  signal: AbortSignal,
): Promise<Offline | null> {
  try {
    await apiGet(
      `/workspaces/${encodeURIComponent(workspaceId)}/files?path=.`,
      { signal },
    );
    return null;
  } catch (err) {
    if (!(err instanceof ApiError) || err.type !== MACHINE_OFFLINE) throw err;
    const ext = err.raw.extensions ?? {};
    return {
      machine: String(ext.machine_name ?? "The machine"),
      lastSeen: typeof ext.last_seen_at === "string" ? ext.last_seen_at : null,
      reason: typeof ext.reason === "string" ? ext.reason : null,
    };
  }
}

// Only a remote machine can be offline, and asking another backend for its
// files is not free: a stopped container starts again on the next read. A
// provider that is not among the choices may be a machine this person may not
// use, so that workspace is asked too.
function useMayBeOffline(workspaceId: string | null): boolean {
  const list = useWorkspaces();
  const listed = list.data?.items.find((w) => w.id === workspaceId);
  // The list holds the first 100 only.
  const single = useQuery({
    queryKey: ["workspaces", workspaceId, "row"],
    queryFn: ({ signal }) =>
      apiGet<Workspace>(
        `/workspaces/${encodeURIComponent(workspaceId as string)}`,
        { signal },
      ),
    enabled: workspaceId != null && !list.isPending && listed == null,
  });
  const providerId = (listed ?? single.data)?.provider_id;
  const choices = useProviderChoices(providerId != null);
  if (providerId == null || choices.data == null) return false;
  const choice = choices.data.items.find((p) => p.id === providerId);
  return choice == null || choice.kind === "remote";
}

/** The offline machine under a workspace, or null. Readers share one query. */
export function useOfflineMachine(workspaceId: string | null): Offline | null {
  const mayBeOffline = useMayBeOffline(workspaceId);
  const { data } = useQuery({
    queryKey: ["workspaces", workspaceId, "machine"],
    queryFn: ({ signal }) => askMachine(workspaceId as string, signal),
    enabled: mayBeOffline,
    refetchInterval: ASK_AGAIN_MS,
  });
  return data ?? null;
}

function title({ machine, lastSeen, reason }: Offline): string {
  if (reason != null) {
    return `${machine} cannot be used now. ${reason.replace(/\.+$/, "")}.`;
  }
  return `${machine} is offline. ${
    lastSeen == null
      ? "It has never connected."
      : `Last seen ${formatClock(lastSeen)}.`
  }`;
}

// A remote workspace whose machine is off, or cannot use it now: nothing in it
// can be reached until that changes, and it can be forgotten from here.
export function MachineOfflineBanner({ workspaceId }: { workspaceId: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const offline = useOfflineMachine(workspaceId);
  const kept = useStoredFilesUsage(workspaceId, confirming).data?.files;

  if (offline == null) return null;

  const forget = async () => {
    setBusy(true);
    setError(null);
    try {
      await apiDelete(
        `/workspaces/${encodeURIComponent(workspaceId)}?forget=true`,
      );
      // Cleared first: the studio returns to the active workspace.
      usePreferences.getState().setActiveWorkspace(null);
      await queryClient.invalidateQueries({
        queryKey: queryKeys.workspaces,
        exact: true,
      });
      navigate("/studio");
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <Banner tone="warn" title={title(offline)} className="m-3 mb-0">
        <Button
          variant="secondary"
          size="sm"
          className="mt-2"
          onClick={() => {
            setError(null);
            setConfirming(true);
          }}
        >
          Forget this workspace
        </Button>
      </Banner>
      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title="Forget this workspace?"
        description={`Primer drops the workspace and its sessions. The files stay on ${offline.machine}.${
          kept === 0
            ? ""
            : ` Its stored files${kept == null ? "" : ` (${kept})`} are deleted too.`
        }`}
        confirmLabel="Forget"
        busy={busy}
        error={error}
        onConfirm={() => void forget()}
      />
    </>
  );
}
