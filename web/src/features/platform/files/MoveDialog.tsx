import { useState } from "react";
import { readRefusal } from "@/api/client";
import { Button, Dialog, FormField, Input } from "@/components/ui";
import { moveStored, type StoredItem } from "./use-stored-files";

/** Rename and move are one thing: the item gets another path. */
export function MoveDialog({
  workspaceId,
  item,
  onClose,
  onTried,
}: {
  workspaceId: string;
  item: StoredItem;
  onClose: () => void;
  /** Also after a failure: part of a folder may be moved. */
  onTried: () => void;
}) {
  const [path, setPath] = useState(item.path);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  // Untouched, a name that begins or ends with a space stays as it is.
  const wanted = path === item.path ? path : path.trim();
  // The answer is shown here, so the dialog stays until it is in.
  const close = () => {
    if (!busy) onClose();
  };

  const move = async () => {
    if (busy || !wanted || wanted === item.path) return;
    setBusy(true);
    setProblem(null);
    try {
      await moveStored(workspaceId, item.path, wanted);
      onClose();
    } catch (err) {
      setProblem(readRefusal(err).message);
      setBusy(false);
    }
    onTried();
  };

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) close();
      }}
      title={`Rename or move this ${item.kind}`}
      description="Links to the old path stop working."
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void move();
        }}
      >
        <FormField
          label="New path"
          help="Folders in the path are made as needed."
          error={problem ?? undefined}
        >
          <Input
            value={path}
            onChange={(e) => setPath(e.target.value)}
            autoComplete="off"
            spellCheck={false}
          />
        </FormField>
        <div className="mt-4 flex justify-end gap-2">
          <Button
            type="button"
            variant="ghost"
            aria-disabled={busy ? true : undefined}
            onClick={close}
          >
            Cancel
          </Button>
          <Button
            type="submit"
            busy={busy}
            blocked={!wanted || wanted === item.path}
          >
            Move
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
