import { lazy, Suspense } from "react";
import { useQuery } from "@tanstack/react-query";
import { NavLink } from "react-router-dom";
import {
  BookOpen,
  Layers,
  MessageSquare,
  SlidersHorizontal,
} from "lucide-react";
import { fetchConsoleConfig } from "@/api/client";
import { useEventStreamStore } from "@/api/event-stream";
import { Tooltip } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useAuth } from "@/features/auth/useAuth";

// The account popover loads on demand: its radix machinery never rides
// the first paint.
const AccountCorner = lazy(() =>
  import("./AccountCorner").then((m) => ({ default: m.AccountCorner })),
);

// The 48px left rail: brand, the three first-class destinations, and the
// account corner. Every icon-only control carries an aria-label.
export function ActivityBar({ isAdmin }: { isAdmin: boolean }) {
  const streamStatus = useEventStreamStore((s) => s.status);
  const { username, role, logout, logoutAll } = useAuth();

  const config = useQuery({
    queryKey: ["console-config"],
    queryFn: () => fetchConsoleConfig(),
    staleTime: Infinity,
  });
  const docsUrl = config.data?.docs_url ?? null;

  const dotTone =
    streamStatus === "live"
      ? "bg-success"
      : streamStatus === "offline"
        ? "bg-danger"
        : "bg-warn";
  const dotLabel =
    streamStatus === "live"
      ? "Live updates connected"
      : streamStatus === "offline"
        ? "Live updates offline"
        : "Connecting to live updates";

  return (
    <nav
      aria-label="Primary"
      className="hidden w-12 shrink-0 flex-col items-center gap-1 border-r border-border-subtle bg-bg-1 py-2 md:flex"
    >
      <NavLink
        to="/studio"
        aria-label="Primer home"
        className="rounded-md p-1.5 hover:bg-bg-hover"
      >
        <img
          src="/console-next/brand/logo-mono.svg"
          alt=""
          width={24}
          height={24}
        />
      </NavLink>

      <NavIcon to="/studio" label="Studio" Icon={MessageSquare} />
      <NavIcon to="/platform" label="Platform" Icon={Layers} />
      {isAdmin ? (
        <NavIcon to="/system" label="System" Icon={SlidersHorizontal} />
      ) : null}

      <div className="mt-auto flex flex-col items-center gap-2">
        <Tooltip content={dotLabel} side="right">
          <span
            aria-label={dotLabel}
            role="status"
            className={cn("mb-1 block h-2.5 w-2.5 rounded-full", dotTone)}
          />
        </Tooltip>
        {docsUrl ? (
          <Tooltip content="External documentation" side="right">
            <a
              href={docsUrl}
              target="_blank"
              rel="noreferrer"
              aria-label="External documentation"
              className="rounded-md p-2 text-text-muted hover:bg-bg-hover hover:text-text"
            >
              <BookOpen aria-hidden="true" size={18} />
            </a>
          </Tooltip>
        ) : null}
        <Suspense fallback={<span className="block h-8 w-8" />}>
          <AccountCorner
            username={username}
            role={role}
            isAdmin={isAdmin}
            onLogout={() => void logout()}
            onLogoutAll={() => void logoutAll()}
          />
        </Suspense>
      </div>
    </nav>
  );
}

function NavIcon({
  to,
  label,
  Icon,
}: {
  to: string;
  label: string;
  Icon: typeof MessageSquare;
}) {
  return (
    <Tooltip content={label} side="right">
      <NavLink
        to={to}
        aria-label={label}
        className={({ isActive }) =>
          cn(
            "rounded-md p-2 text-text-muted hover:bg-bg-hover hover:text-text",
            isActive && "bg-accent-dim text-accent",
          )
        }
      >
        <Icon aria-hidden="true" size={18} />
      </NavLink>
    </Tooltip>
  );
}
