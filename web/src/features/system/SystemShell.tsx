import { lazy, Suspense } from "react";
import {
  Navigate,
  Route,
  Routes,
  NavLink,
  useLocation,
} from "react-router-dom";
import { Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useAuth } from "@/features/auth/useAuth";
import { SectionSwitcher } from "@/features/shell/SectionSwitcher";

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
  items: Array<{ slug: string; label: string }>;
}> = [
  {
    title: "Operations",
    items: [
      { slug: "dashboard", label: "Dashboard" },
      { slug: "activity", label: "Activity" },
      { slug: "selfrepair", label: "Self-repair" },
    ],
  },
  {
    title: "Access",
    items: [
      { slug: "users", label: "Users" },
      { slug: "api-keys", label: "API keys" },
      { slug: "sso", label: "SSO" },
    ],
  },
  {
    title: "Services",
    items: [
      { slug: "mcp", label: "MCP server" },
      { slug: "internal-collections", label: "Internal collections" },
      { slug: "profile", label: "Profile" },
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
          items: [{ slug: "profile", label: "Profile" }],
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
                    "block rounded-md px-2 py-1.5 text-[13px] text-text-secondary hover:bg-bg-hover hover:text-text",
                    activeSlug === item.slug && "bg-accent-dim text-accent",
                  )}
                >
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
                "block rounded-md px-2 py-1.5 text-[13px] text-text-secondary hover:bg-bg-hover hover:text-text",
                activeSlug === "profile" && "bg-accent-dim text-accent",
              )}
            >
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
      </main>
    </div>
  );
}
