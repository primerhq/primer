import { lazy, Suspense, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Files, Inbox, Layers, MoreHorizontal } from "lucide-react";
import { apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { Badge, Sheet, Skeleton } from "@/components/ui";
import { useAuth } from "@/features/auth/useAuth";
import { usePaletteStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import { useWorkspaces } from "@/features/studio/use-workspaces";
import type { PendingYieldsResp } from "@/api/types";
import { ThemeSwitcher } from "./ThemeSwitcher";

// The two browser panels load on demand: they only ride this chunk once a
// phone user actually opens the Spaces or Files sheet.
const StudioLeftRail = lazy(() =>
  import("@/features/studio/StudioLeftRail").then((m) => ({
    default: m.StudioLeftRail,
  })),
);
const StudioRightPanel = lazy(() =>
  import("@/features/studio/StudioRightPanel").then((m) => ({
    default: m.StudioRightPanel,
  })),
);

type SheetKind = "inbox" | "spaces" | "files" | "more";

// The mobile thumb-zone navigation: a fixed 56px bar with four equally
// sized targets (Inbox, Spaces, Files, More), each opening a full Sheet
// with scrim, Close, Escape dismiss and focus trap (Radix provides the
// last three). Hidden at >= 768px, where the ActivityBar takes over.
export function MobileBottomNav() {
  const [sheet, setSheet] = useState<SheetKind | null>(null);
  const close = (): void => setSheet(null);

  const { data: yields } = useQuery({
    queryKey: queryKeys.pendingYields,
    queryFn: ({ signal }) =>
      apiGet<PendingYieldsResp>("/yields/pending", { signal }),
  });
  const pendingCount = yields?.total ?? yields?.items?.length ?? 0;

  return (
    <nav
      aria-label="Mobile navigation"
      className="fixed inset-x-0 bottom-0 z-40 flex min-h-[56px] items-stretch border-t border-border-subtle bg-bg-1 pb-[env(safe-area-inset-bottom)] md:hidden"
    >
      <NavButton
        label="Inbox"
        Icon={Inbox}
        badge={pendingCount}
        onClick={() => setSheet("inbox")}
      />
      <NavButton
        label="Spaces"
        Icon={Layers}
        onClick={() => setSheet("spaces")}
      />
      <NavButton label="Files" Icon={Files} onClick={() => setSheet("files")} />
      <NavButton
        label="More"
        Icon={MoreHorizontal}
        onClick={() => setSheet("more")}
      />

      <Sheet
        open={sheet === "inbox"}
        onOpenChange={(open) => setSheet(open ? "inbox" : null)}
        title="Inbox"
        description="Sessions waiting on you"
      >
        <InboxList onDone={close} />
      </Sheet>
      <Sheet
        open={sheet === "spaces"}
        onOpenChange={(open) => setSheet(open ? "spaces" : null)}
        title="Spaces"
        description="Workspaces and their sessions"
      >
        <Suspense fallback={<Skeleton className="h-40 w-full" />}>
          <StudioLeftRail embedded />
        </Suspense>
      </Sheet>
      <Sheet
        open={sheet === "files"}
        onOpenChange={(open) => setSheet(open ? "files" : null)}
        title="Files and audit"
        description="The active workspace's files and audit log"
      >
        <FilesSheet />
      </Sheet>
      <Sheet
        open={sheet === "more"}
        onOpenChange={(open) => setSheet(open ? "more" : null)}
        title="More"
      >
        <MoreList onDone={close} />
      </Sheet>
    </nav>
  );
}

function NavButton({
  label,
  Icon,
  badge,
  onClick,
}: {
  label: string;
  Icon: typeof Inbox;
  badge?: number;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      aria-label={
        badge != null && badge > 0 ? `${label} ${badge} pending` : label
      }
      onClick={onClick}
      className="relative flex min-h-[44px] flex-1 flex-col items-center justify-center gap-0.5 py-1.5 text-text-secondary hover:text-text"
    >
      <Icon aria-hidden="true" size={20} />
      {/* The trailing space is load-bearing: axe's label-content-name rule
          sees the badge's "1" concatenated with the label, and the space
          keeps the tokens apart so the accessible name contains them. */}
      <span className="text-[12px] leading-none">{label} </span>
      {badge != null && badge > 0 ? (
        <span
          aria-hidden="true"
          className="tabular absolute right-[18%] top-0.5 rounded-full bg-attention px-1.5 text-[11px] font-semibold leading-4 text-attention-fg"
        >
          {badge}
        </span>
      ) : null}
    </button>
  );
}

// The inbox rows: every pending yield links straight to its session.
function InboxList({ onDone }: { onDone: () => void }) {
  const navigate = useNavigate();
  const { data: yields } = useQuery({
    queryKey: queryKeys.pendingYields,
    queryFn: ({ signal }) =>
      apiGet<PendingYieldsResp>("/yields/pending", { signal }),
  });
  const items = yields?.items ?? [];
  if (items.length === 0) {
    return (
      <p className="py-2 text-[14px] text-text-secondary">
        Nothing is waiting on you.
      </p>
    );
  }
  // One session can hold several pending gates, so the key carries the
  // kind and position too; computed here (not in JSX) so the list stays
  // stable and the index never rides a JSX key attribute.
  const rows = items.map((item, index) => ({
    item,
    key: `${item.session_id}-${item.kind}-${index}`,
  }));
  return (
    <ul aria-label="Pending items" className="flex flex-col gap-1">
      {rows.map(({ item, key }) => (
        <li key={key}>
          <button
            type="button"
            className="flex min-h-[44px] w-full flex-col items-start gap-0.5 rounded-md px-3 py-2 text-left hover:bg-bg-hover"
            onClick={() => {
              navigate(
                `/studio/w/${encodeURIComponent(item.workspace_id)}/s/${encodeURIComponent(item.session_id)}`,
              );
              onDone();
            }}
          >
            <span className="flex items-center gap-2 text-[14px] font-medium text-text">
              <Badge tone={item.kind === "approval" ? "attention" : "neutral"}>
                {item.kind === "approval"
                  ? "Approval"
                  : item.kind === "ask"
                    ? "Question"
                    : "Parked"}
              </Badge>
              <span className="truncate">
                {item.session_name ?? item.session_id}
              </span>
            </span>
            {item.workspace_name ? (
              <span className="text-[12px] text-text-muted">
                {item.workspace_name}
              </span>
            ) : null}
          </button>
        </li>
      ))}
    </ul>
  );
}

// The Files sheet binds to the active workspace (falling back to the first).
function FilesSheet() {
  const { data: workspacePage } = useWorkspaces();
  const activeWorkspaceId = usePreferences((s) => s.activeWorkspaceId);
  const workspaceId =
    activeWorkspaceId ?? workspacePage?.items?.[0]?.id ?? null;
  if (workspaceId == null) {
    return (
      <p className="py-2 text-[14px] text-text-secondary">
        No workspace is available yet.
      </p>
    );
  }
  return (
    <Suspense fallback={<Skeleton className="h-40 w-full" />}>
      <StudioRightPanel embedded workspaceId={workspaceId} />
    </Suspense>
  );
}

// The More sheet: the rest of the console, one 44px row per destination.
function MoreList({ onDone }: { onDone: () => void }) {
  const navigate = useNavigate();
  const { isAdmin, auth, logout } = useAuth();
  const go = (path: string): void => {
    navigate(path);
    onDone();
  };
  return (
    <div className="flex flex-col gap-1">
      <MoreRow label="Platform" onClick={() => go("/platform/providers")} />
      <MoreRow
        label={isAdmin ? "System" : "Profile"}
        onClick={() => go(isAdmin ? "/system/dashboard" : "/system/profile")}
      />
      <MoreRow
        label="Command palette"
        onClick={() => {
          usePaletteStore.getState().setOpen(true);
          onDone();
        }}
      />
      <div className="flex min-h-[44px] flex-col justify-center gap-1 px-3">
        <p className="text-[12px] font-semibold uppercase tracking-wide text-text-muted">
          Theme
        </p>
        <ThemeSwitcher />
      </div>
      <a
        href="/console/"
        className="flex min-h-[44px] items-center rounded-md px-3 text-[14px] text-text-secondary hover:bg-bg-hover hover:text-text"
      >
        Classic console
      </a>
      <button
        type="button"
        className="flex min-h-[44px] w-full items-center rounded-md px-3 text-left text-[14px] text-danger hover:bg-bg-hover"
        onClick={() => void logout()}
      >
        Log out{auth?.username != null ? ` (${auth.username})` : ""}
      </button>
    </div>
  );
}

function MoreRow({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <button
      type="button"
      className="flex min-h-[44px] w-full items-center rounded-md px-3 text-left text-[14px] text-text-secondary hover:bg-bg-hover hover:text-text"
      onClick={onClick}
    >
      {label}
    </button>
  );
}
