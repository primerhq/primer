import { Button } from "@/components/ui/Button";
import {
  cancelUploads,
  inProgress,
  isSaving,
  sendAgain,
  type Upload,
  useUploads,
} from "./uploads";

const files = (n: number): string => (n === 1 ? "1 file" : `${n} files`);

function headline(uploads: Upload[]): string {
  const active = uploads.filter(inProgress).length;
  if (active > 0) return `Uploading ${files(active)}`;
  if (uploads.length === 0) return "";
  return uploads.length === 1
    ? "1 upload needs you"
    : `${uploads.length} uploads need you`;
}

export function UploadList({ workspaceId }: { workspaceId: string }) {
  const uploads = useUploads((s) => s.uploads);
  const mine = uploads.filter((u) => u.workspaceId === workspaceId);
  const header = headline(mine);
  return (
    <>
      {/* Always there: a screen reader tells of a change only in an element it knows. */}
      <p role="status" className="sr-only">
        {header}
      </p>
      {mine.length > 0 ? <Rows header={header} mine={mine} /> : null}
    </>
  );
}

function Rows({ header, mine }: { header: string; mine: Upload[] }) {
  const taken = mine.filter((u) => u.status === "taken");
  const failed = mine.filter((u) => u.status === "failed");
  const stoppable = mine.filter((u) => !isSaving(u));

  return (
    <section
      aria-label="Uploads"
      className="rounded-md border border-border-control bg-bg-1 p-3 text-[13px]"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p aria-hidden="true" className="font-medium">
          {header}
        </p>
        <div className="flex flex-wrap gap-2">
          {taken.length >= 2 ? (
            <Button
              size="sm"
              variant="ghost"
              onClick={() =>
                sendAgain(
                  taken.map((u) => u.id),
                  true,
                )
              }
            >
              Replace all
            </Button>
          ) : null}
          {failed.length >= 2 ? (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => sendAgain(failed.map((u) => u.id))}
            >
              Retry all
            </Button>
          ) : null}
          {stoppable.length >= 2 ? (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => cancelUploads(stoppable.map((u) => u.id))}
            >
              Cancel all
            </Button>
          ) : null}
        </div>
      </div>
      <ul className="mt-2 max-h-64 overflow-y-auto">
        {mine.map((u) => (
          <li
            key={u.id}
            className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-border-subtle py-1.5 last:border-b-0"
          >
            <span
              className="w-full min-w-0 truncate font-mono sm:w-64"
              title={u.path}
            >
              {u.path}
            </span>
            {u.status === "waiting" ? (
              <span className="flex-1 text-text-secondary">Waiting</span>
            ) : null}
            {isSaving(u) ? (
              <span className="flex-1 text-text-secondary">Saving</span>
            ) : null}
            {u.status === "sending" && !isSaving(u) ? (
              <>
                <progress
                  className="h-1.5 min-w-0 flex-1 appearance-none overflow-hidden rounded-full bg-bg-hover [&::-moz-progress-bar]:bg-accent [&::-webkit-progress-bar]:bg-transparent [&::-webkit-progress-value]:bg-accent"
                  max={1}
                  value={u.progress}
                  aria-label={`Upload of ${u.path}`}
                />
                <span className="w-10 text-right tabular-nums text-text-secondary">
                  {Math.round(u.progress * 100)}%
                </span>
              </>
            ) : null}
            {u.problem ? (
              <span
                className={
                  u.status === "failed"
                    ? "min-w-0 flex-1 text-danger"
                    : "min-w-0 flex-1 text-text-secondary"
                }
              >
                {u.problem}
              </span>
            ) : null}
            <span className="flex flex-wrap gap-2">
              {u.status === "taken" ? (
                <>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Replace ${u.path}`}
                    onClick={() => sendAgain([u.id], true)}
                  >
                    Replace
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Skip ${u.path}`}
                    onClick={() => cancelUploads([u.id])}
                  >
                    Skip
                  </Button>
                </>
              ) : null}
              {u.status === "failed" ? (
                <>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Retry ${u.path}`}
                    onClick={() => sendAgain([u.id])}
                  >
                    Retry
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Dismiss ${u.path}`}
                    onClick={() => cancelUploads([u.id])}
                  >
                    Dismiss
                  </Button>
                </>
              ) : null}
              {inProgress(u) && !isSaving(u) ? (
                <Button
                  size="sm"
                  variant="ghost"
                  aria-label={`Cancel ${u.path}`}
                  onClick={() => cancelUploads([u.id])}
                >
                  Cancel
                </Button>
              ) : null}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}
