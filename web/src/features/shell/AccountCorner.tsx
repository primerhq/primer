import { Link } from "react-router-dom";
import { LogOut } from "lucide-react";
import { Badge, Button, Popover } from "@/components/ui";
import { ThemeSwitcher } from "./ThemeSwitcher";

// The avatar popover: who you are, the theme control, and the account
// exits. Lazy-loaded: the radix popover machinery rides this chunk, not
// the first paint. "Classic console" stays reachable during the
// strangler rollout.
export function AccountCorner({
  username,
  role,
  isAdmin,
  onLogout,
  onLogoutAll,
}: {
  username: string | null;
  role: string | null;
  isAdmin: boolean;
  onLogout: () => void;
  onLogoutAll: () => void;
}) {
  return (
    <Popover
      trigger={
        <button
          type="button"
          aria-label="Account menu"
          aria-haspopup="menu"
          className="flex h-8 w-8 items-center justify-center rounded-full bg-accent-dim text-[12px] font-semibold text-accent hover:bg-bg-hover"
        >
          {(username ?? "?").slice(0, 1).toUpperCase()}
        </button>
      }
    >
      <div className="flex w-[240px] flex-col gap-3 p-1" role="menu">
        <div className="flex items-center gap-2">
          <span className="truncate text-[14px] font-medium text-text">
            {username ?? "Signed out"}
          </span>
          {isAdmin ? <Badge tone="accent">Admin</Badge> : null}
          {!isAdmin && role ? <Badge tone="neutral">{role}</Badge> : null}
        </div>
        <ThemeSwitcher />
        <Link
          to="/system/profile"
          role="menuitem"
          className="rounded-md px-2 py-1.5 text-[13px] text-text hover:bg-bg-hover"
        >
          Profile
        </Link>
        <a
          href="/console/"
          role="menuitem"
          className="rounded-md px-2 py-1.5 text-[13px] text-text hover:bg-bg-hover"
        >
          Classic console
        </a>
        <Button
          variant="ghost"
          size="sm"
          className="justify-start"
          onClick={onLogout}
        >
          <LogOut aria-hidden="true" size={14} />
          Log out
        </Button>
        <Button
          variant="ghost"
          size="sm"
          className="justify-start"
          onClick={onLogoutAll}
        >
          Sign out everywhere
        </Button>
      </div>
    </Popover>
  );
}
