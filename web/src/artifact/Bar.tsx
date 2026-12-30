import { Badge } from "@/components/ui/Badge";

export function Bar({
  title,
  author,
  draft,
}: {
  title: string;
  author: string | null;
  draft: boolean;
}) {
  return (
    <header className="flex h-11 shrink-0 items-center gap-2 border-b border-border-subtle bg-bg-1 px-3">
      <h1 className="min-w-0 flex-1 truncate text-[13px] font-semibold text-text">
        {title}
      </h1>
      {author ? (
        <p className="min-w-0 max-w-[40%] truncate text-[12px] text-text-muted">
          by {author}
        </p>
      ) : null}
      {draft ? (
        <Badge tone="warn" className="shrink-0">
          Draft
        </Badge>
      ) : null}
    </header>
  );
}
