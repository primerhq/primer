import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { apiDelete } from "@/api/client";
import { ConfirmDialog } from "./ConfirmDialog";

export interface UseEntityDelete {
  /** Ask to delete one row by id; opens the confirm dialog. */
  requestDelete: (id: string) => void;
  /** The confirm dialog element; render it once per page. */
  dialog: React.ReactNode;
}

// Single-row delete with the shared ConfirmDialog: busy keeps focus, a
// refusal renders inline without closing, and the list query is invalidated
// on success. Pages call requestDelete(id) from a row menu and render
// dialog once.
export function useEntityDelete(basePath: string): UseEntityDelete {
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const queryClient = useQueryClient();

  const requestDelete = (id: string) => {
    setPendingId(id);
    setError(null);
  };

  const confirm = async () => {
    if (pendingId == null) return;
    setBusy(true);
    setError(null);
    try {
      await apiDelete(`${basePath}/${encodeURIComponent(pendingId)}`);
      await queryClient.invalidateQueries({ queryKey: ["platform", basePath] });
      setPendingId(null);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  const dialog = (
    <ConfirmDialog
      open={pendingId != null}
      onOpenChange={(open) => {
        if (!open) setPendingId(null);
      }}
      title={pendingId ? `Delete ${pendingId}?` : "Delete"}
      description="This removes the row. This cannot be undone."
      confirmLabel="Delete"
      busy={busy}
      error={error}
      onConfirm={confirm}
    />
  );

  return { requestDelete, dialog };
}
