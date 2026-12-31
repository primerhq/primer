import { lazy, Suspense } from "react";
import {
  Navigate,
  Route,
  Routes,
  NavLink,
  useLocation,
} from "react-router-dom";
import {
  Activity,
  Boxes,
  Gauge,
  Globe,
  HeartPulse,
  KeyRound,
  Plug,
  ShieldCheck,
  User,
  Users,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useAuth } from "@/features/auth/useAuth";
import { SectionSwitcher } from "@/features/shell/SectionSwitcher";
import { StoredSecretsNotice } from "./StoredSecretsNotice";

// Every System page is lazy-loaded so the cold-boot entry bundle stays
// small; the fallback is a skeleton, never a bare "Loading..." string.
const DashboardPage = lazy(() =>
  import("./DashboardPage").then((m) => ({ default: m.DashboardPage })),
);
const ActivityPage = lazy(() =>
  import("./ActivityPage").then((m) => ({ default: m.ActivityPage })),
);
const SelfRepairPage = lazy(() =>
  import("./SelfRepairPage").then((m) => ({ default: m.SelfRepairPage })),
);
const UsersPage = lazy(() =>
  import("./UsersPage").then((m) => ({ default: m.UsersPage })),
);
const ApiKeysPage = lazy(() =>
  import("./ApiKeysPage").then((m) => ({ default: m.ApiKeysPage })),
);
const SsoPage = lazy(() =>
  import("./SsoPage").then((m) => ({ default: m.SsoPage })),
);
const McpPage = lazy(() =>
  import("./McpPage").then((m) => ({ default: m.McpPage })),
);
const TrustedSitesPage = lazy(() =>
  import("./TrustedSitesPage").then((m) => ({ default: m.TrustedSitesPage })),
);
const InternalCollectionsPage = lazy(() =>
  import("./InternalCollectionsPage").then((m) => ({
    default: m.InternalCollectionsPage,
  })),
);
const ProfilePage = lazy(() =>
  import("./ProfilePage").then((m) => ({ default: m.ProfilePage })),
);

// The admin-only sections. Non-admins see Profile alone and are redirected
// away from anything here.
const CLUSTERS: Array<{
  title: string;
  items: Array<{ slug: string; label: string; icon: LucideIcon }>;
}> = [
  {
    title: "Operations",
    items: [
      { slug: "dashboard", label: "Dashboard", icon: Gauge },
      { slug: "activity", label: "Activity", icon: Activity },
      { slug: "selfrepair", label: "Self-repair", icon: HeartPulse },
    ],
  },
  {
    title: "Access",
    items: [
      { slug: "users", label: "Users", icon: Users },
      { slug: "api-keys", label: "API keys", icon: KeyRound },
      { slug: "sso", label: "SSO", icon: ShieldCheck },
      { slug: "trusted-sites", label: "Trusted sites", icon: Globe },
    ],
  },
  {
    title: "Services",
    items: [
      { slug: "mcp", label: "MCP server", icon: Plug },
      {
        slug: "internal-collections",
        label: "Internal collections",
        icon: Boxes,
      },
      { slug: "profile", label: "Profile", icon: User },
    ],
  },
];

function PageFallback() {
  return (
    <section
      className="flex flex-col gap-3"
      aria-label="Loading page"
      data-testid="page-loading"
    >
      <Skeleton className="h-8 w-64" />
      <Skeleton className="h-4 w-96" />
      <Skeleton className="h-24 w-full" />
    </section>
  );
}

export function SystemShell() {
  const { isAdmin } = useAuth();
  const location = useLocation();
  const activeSlug =
    location.pathname.replace(/^\/system\/?/, "").split("/")[0] ?? "";
  const landing = isAdmin ? "/system/dashboard" : "/system/profile";
  const groups = isAdmin
    ? CLUSTERS
    : [
        {
          title: "Account",
          items: [{ slug: "profile", label: "Profile", icon: User }],
        },
      ];

  return (
    <div className="flex min-h-0 flex-1">
      <nav
        aria-label="System"
        className="hidden w-[240px] shrink-0 overflow-y-auto border-r border-border-subtle bg-bg-1 p-3 md:block"
      >
        {isAdmin ? (
          CLUSTERS.map((cluster) => (
            <div key={cluster.title} className="mb-4">
              <p className="mb-1 px-2 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
                {cluster.title}
              </p>
              {cluster.items.map((item) => (
                <NavLink
                  key={item.slug}
                  to={`/system/${item.slug}`}
                  aria-current={activeSlug === item.slug ? "page" : undefined}
                  className={cn(
                    "relative flex items-center gap-2 rounded-md px-2 py-1.5 text-[13px] text-text-secondary transition-colors duration-150 hover:bg-bg-hover hover:text-text",
                    activeSlug === item.slug && "bg-accent-dim text-accent",
                  )}
                >
                  {activeSlug === item.slug ? (
                    <span
                      aria-hidden="true"
                      className="absolute left-0 top-1/2 h-4 w-0.5 -translate-y-1/2 rounded-full bg-accent"
                    />
                  ) : null}
                  <item.icon
                    aria-hidden="true"
                    size={15}
                    className="shrink-0"
                  />
                  {item.label}
                </NavLink>
              ))}
            </div>
          ))
        ) : (
          <div className="mb-4">
            <NavLink
              to="/system/profile"
              aria-current={activeSlug === "profile" ? "page" : undefined}
              className={cn(
                "relative flex items-center gap-2 rounded-md px-2 py-1.5 text-[13px] text-text-secondary transition-colors duration-150 hover:bg-bg-hover hover:text-text",
                activeSlug === "profile" && "bg-accent-dim text-accent",
              )}
            >
              {activeSlug === "profile" ? (
                <span
                  aria-hidden="true"
                  className="absolute left-0 top-1/2 h-4 w-0.5 -translate-y-1/2 rounded-full bg-accent"
                />
              ) : null}
              <User aria-hidden="true" size={15} className="shrink-0" />
              Profile
            </NavLink>
          </div>
        )}
      </nav>
      <main className="flex min-h-0 min-w-0 flex-1 flex-col">
        <SectionSwitcher
          ariaLabel="System"
          groups={groups}
          activeSlug={activeSlug}
          basePath="/system"
        />
        <div className="min-h-0 flex-1 overflow-y-auto p-6">
          <StoredSecretsNotice />
          <div className="mx-auto flex min-h-0 w-full max-w-[1380px] flex-1 flex-col">
            <Suspense fallback={<PageFallback />}>
              <Routes>
                <Route index element={<Navigate to={landing} replace />} />
                <Route path="profile" element={<ProfilePage />} />
                {isAdmin ? (
                  <>
                    <Route path="dashboard" element={<DashboardPage />} />
                    <Route path="activity" element={<ActivityPage />} />
                    <Route path="selfrepair" element={<SelfRepairPage />} />
                    <Route path="users" element={<UsersPage />} />
                    <Route path="api-keys" element={<ApiKeysPage />} />
                    <Route path="sso" element={<SsoPage />} />
                    <Route
                      path="trusted-sites"
                      element={<TrustedSitesPage />}
                    />
                    <Route path="mcp" element={<McpPage />} />
                    <Route
                      path="internal-collections"
                      element={<InternalCollectionsPage />}
                    />
                  </>
                ) : null}
                <Route path="*" element={<Navigate to={landing} replace />} />
              </Routes>
            </Suspense>
          </div>
        </div>
      </main>
    </div>
  );
}
