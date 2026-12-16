import { NavLink, Route, Routes, useLocation } from "react-router-dom";
import { Button } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useAuth } from "@/features/auth/useAuth";
import { ThemeSwitcher } from "./ThemeSwitcher";

// The System area. Profile works right away (who you are, your role, the
// theme control, the sign-out exits); the rest is route-aware scaffold
// until Phase 4.
const SECTIONS = [
  { slug: "profile", label: "Profile" },
  { slug: "users", label: "Users" },
  { slug: "workers", label: "Workers" },
  { slug: "health", label: "Health" },
];

export function SystemPlaceholderShell() {
  const location = useLocation();
  const activeSlug = location.pathname.replace(/^\/system\/?/, "") || "profile";

  return (
    <div className="flex min-h-0 flex-1">
      <nav
        aria-label="System"
        className="w-[220px] shrink-0 overflow-y-auto border-r border-border-subtle bg-bg-1 p-3"
      >
        {SECTIONS.map((section) => (
          <NavLink
            key={section.slug}
            to={`/system/${section.slug}`}
            aria-current={activeSlug === section.slug ? "page" : undefined}
            className={cn(
              "block rounded-md px-2 py-1.5 text-[13px] text-text-secondary hover:bg-bg-hover hover:text-text",
              activeSlug === section.slug && "bg-accent-dim text-accent",
            )}
          >
            {section.label}
          </NavLink>
        ))}
      </nav>
      <main className="min-w-0 flex-1 overflow-y-auto p-6">
        <Routes>
          <Route index element={<ProfileSection />} />
          <Route path="profile" element={<ProfileSection />} />
          <Route path="users" element={<SystemScaffold title="Users" />} />
          <Route path="workers" element={<SystemScaffold title="Workers" />} />
          <Route path="health" element={<SystemScaffold title="Health" />} />
          <Route path="*" element={<SystemScaffold title="System" />} />
        </Routes>
      </main>
    </div>
  );
}

// The working Profile section: identity, role, theme, sign-out.
function ProfileSection() {
  const { auth, isAdmin, role, username, logout, logoutAll } = useAuth();

  return (
    <div className="flex max-w-[52ch] flex-col gap-5">
      <div>
        <h1 className="text-[18px] font-semibold text-text">Profile</h1>
        <p className="mt-1 text-[14px] text-text-secondary">
          Your account on this installation.
        </p>
      </div>
      <dl className="flex flex-col gap-3 rounded-lg border border-border-subtle bg-bg-elev p-4">
        <div className="flex items-center justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Username</dt>
          <dd className="text-[14px] text-text">{username ?? "-"}</dd>
        </div>
        <div className="flex items-center justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Role</dt>
          <dd className="text-[14px] text-text">
            {isAdmin ? "Administrator" : (role ?? "-")}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Sign-in method</dt>
          <dd className="text-[14px] text-text">
            {auth?.sign_in_method ?? "-"}
          </dd>
        </div>
      </dl>
      <div className="flex flex-col gap-2">
        <p className="text-[13px] font-medium text-text">Theme</p>
        <ThemeSwitcher />
      </div>
      <div className="flex gap-2">
        <Button variant="secondary" onClick={() => void logout()}>
          Log out
        </Button>
        <Button variant="ghost" onClick={() => void logoutAll()}>
          Sign out everywhere
        </Button>
      </div>
    </div>
  );
}

function SystemScaffold({ title }: { title: string }) {
  return (
    <div className="flex max-w-[60ch] flex-col gap-2">
      <h1 className="text-[18px] font-semibold text-text">{title}</h1>
      <p className="text-[14px] text-text-secondary">
        This surface is being rebuilt for the new console.
      </p>
    </div>
  );
}
