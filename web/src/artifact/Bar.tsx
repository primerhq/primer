import { RotateCw, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";
import type { Need, PageCalls } from "@/artifact/calls";
import { NeedList } from "@/artifact/NeedList";
import type { OpenedArtifact } from "@/artifact/Shell";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Popover } from "@/components/ui/Popover";

/** What the viewer allows the page, read each time it is opened, and the button that takes it back. */
function Allowed({ calls }: { calls: PageCalls }) {
  const [items, setItems] = useState<Need[] | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    calls.allowed().then(setItems, (error: Error) => setFailure(error.message));
  }, [calls]);

  const takeBack = async () => {
    setBusy(true);
    setFailure(null);
    try {
      await calls.takeBack();
      setItems([]);
    } catch (error) {
      setFailure((error as Error).message);
    }
    setBusy(false);
  };

  return (
    <div className="space-y-3 text-[13px] text-text-secondary">
      {failure ? (
        <p role="alert" className="text-danger">
          {failure}
        </p>
      ) : null}
      {items === null && !failure ? <p role="status">Loading</p> : null}
      {items?.length === 0 ? (
        <p>You do not allow this page to do anything in primer.</p>
      ) : null}
      {items?.length ? (
        <>
          <p>You allow this page, as you, to:</p>
          <NeedList needs={items} />
          <Button size="sm" busy={busy} onClick={() => void takeBack()}>
            Take back
          </Button>
        </>
      ) : null}
    </div>
  );
}

function AllowedMenu({ calls }: { calls: PageCalls }) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    // A click in the page is no click here; what shows is that this document loses the focus.
    const leave = () => setOpen(false);
    window.addEventListener("blur", leave);
    return () => window.removeEventListener("blur", leave);
  }, []);
  return (
    <Popover
      align="end"
      open={open}
      onOpenChange={setOpen}
      trigger={
        <Button
          variant="ghost"
          size="icon"
          className="shrink-0"
          aria-label="What this page may do"
        >
          <ShieldCheck aria-hidden="true" size={16} />
        </Button>
      }
    >
      <Allowed calls={calls} />
    </Popover>
  );
}

export function Bar({
  opened,
  calls,
  outdated,
}: {
  opened: OpenedArtifact;
  calls: PageCalls;
  outdated: boolean;
}) {
  const { title, author, version, viewer } = opened;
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
      {version === null ? (
        <Badge tone="warn" className="shrink-0">
          Draft
        </Badge>
      ) : null}
      {outdated ? (
        <Button
          size="sm"
          className="shrink-0"
          onClick={() => window.location.reload()}
        >
          <RotateCw aria-hidden="true" size={14} />
          Load the newest
        </Button>
      ) : null}
      {viewer === null ? null : <AllowedMenu calls={calls} />}
    </header>
  );
}
