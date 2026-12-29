import { File, Folder, MoreHorizontal } from "lucide-react";
import { Link } from "react-router-dom";
import { Button, DropdownMenu, DropdownMenuItem } from "@/components/ui";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";
import { formatSize } from "@/lib/format-size";
import { notifyError, notifySuccess } from "@/lib/notify";
import {
  baseName,
  filesHref,
  type StoredFile,
  type StoredItem,
} from "./use-stored-files";

export interface FileTableProps {
  workspaceId: string;
  folders: string[]; // full paths, such as "reports/may"
  files: StoredFile[];
  canWrite: boolean;
  onMove: (item: StoredItem) => void;
  onDelete: (item: StoredItem) => void;
}

export function FileTable({
  workspaceId,
  folders,
  files,
  canWrite,
  onMove,
  onDelete,
}: FileTableProps) {
  return (
    <div className="overflow-hidden rounded-xl border border-border-subtle bg-bg-1/75 shadow-[inset_0_1px_0_oklch(1_0_0/0.06),var(--shadow-sm)]">
      <div className="flex items-center gap-3 border-b border-border-subtle bg-bg-2/70 px-4 py-2.5">
        <div className="min-w-0 flex-1 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
          Name
        </div>
        <div className="w-20 shrink-0 text-right text-[12px] font-semibold uppercase tracking-wide text-text-muted">
          Size
        </div>
        <div className="w-24 shrink-0 text-right text-[12px] font-semibold uppercase tracking-wide text-text-muted max-sm:hidden">
          Changed
        </div>
        <div className="w-[44px] shrink-0 sm:w-9" aria-hidden="true" />
      </div>
      <ul aria-label="Stored files" className="divide-y divide-border-subtle">
        {folders.map((folder) => {
          const item: StoredItem = { path: folder, kind: "folder" };
          const name = baseName(folder);
          return (
            <li
              key={`folder:${folder}`}
              className="flex items-center gap-3 px-4 py-3 transition-colors duration-150 hover:bg-bg-hover/55"
            >
              <Folder
                aria-hidden="true"
                size={14}
                className="shrink-0 text-text-muted"
              />
              <Link
                to={filesHref(workspaceId, folder)}
                title={folder}
                className="min-w-0 flex-1 truncate text-[13px] text-text-secondary hover:text-text"
              >
                {name}
              </Link>
              <span className="w-20 shrink-0" />
              <span className="w-24 shrink-0 max-sm:hidden" />
              {canWrite ? (
                <span className="shrink-0">
                  <DropdownMenu
                    trigger={
                      <Button
                        variant="ghost"
                        size="icon"
                        aria-label={`Actions for ${name}`}
                      >
                        <MoreHorizontal aria-hidden="true" size={16} />
                      </Button>
                    }
                  >
                    <DropdownMenuItem onSelect={() => onMove(item)}>
                      Rename or move
                    </DropdownMenuItem>
                    <DropdownMenuItem danger onSelect={() => onDelete(item)}>
                      Delete
                    </DropdownMenuItem>
                  </DropdownMenu>
                </span>
              ) : (
                <span className="w-[44px] shrink-0 sm:w-9" aria-hidden="true" />
              )}
            </li>
          );
        })}
        {files.map((file) => {
          const item: StoredItem = { path: file.path, kind: "file" };
          const name = baseName(file.path);
          const changed = formatRelativeDate(file.updated_at);
          return (
            <li
              key={`file:${file.path}`}
              className="flex items-center gap-3 px-4 py-3 transition-colors duration-150 hover:bg-bg-hover/55"
            >
              <File
                aria-hidden="true"
                size={14}
                className="shrink-0 text-text-muted"
              />
              <a
                href={file.link}
                target="_blank"
                rel="noreferrer"
                title={file.path}
                className="min-w-0 flex-1 truncate text-[13px] text-text-secondary hover:text-text"
              >
                {name}
              </a>
              <span className="w-20 shrink-0 text-right text-[12px] tabular-nums text-text-muted">
                {formatSize(file.size)}
              </span>
              <span
                title={formatFullDate(file.updated_at)}
                className="w-24 shrink-0 text-right text-[12px] text-text-muted max-sm:hidden"
              >
                {changed}
              </span>
              <span className="shrink-0">
                <DropdownMenu
                  trigger={
                    <Button
                      variant="ghost"
                      size="icon"
                      aria-label={`Actions for ${name}`}
                    >
                      <MoreHorizontal aria-hidden="true" size={16} />
                    </Button>
                  }
                >
                  <DropdownMenuItem onSelect={() => void copyLink(file.link)}>
                    Copy link
                  </DropdownMenuItem>
                  {canWrite ? (
                    <>
                      <DropdownMenuItem onSelect={() => onMove(item)}>
                        Rename or move
                      </DropdownMenuItem>
                      <DropdownMenuItem danger onSelect={() => onDelete(item)}>
                        Delete
                      </DropdownMenuItem>
                    </>
                  ) : null}
                </DropdownMenu>
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

async function copyLink(link: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(window.location.origin + link);
    notifySuccess("Link copied");
  } catch (err) {
    notifyError(err, "The link could not be copied.");
  }
}
