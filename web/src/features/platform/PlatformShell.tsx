import { lazy, Suspense } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { NavLink } from "react-router-dom";
import { Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";

// The Platform area: a clean 4-group, 13-item sidebar. Every surface is
// lazy-loaded so the cold-boot entry bundle stays small; the fallback is
// a skeleton, never a bare "Loading..." string.
const GROUPS: Array<{
  title: string;
  items: Array<{ slug: string; label: string }>;
}> = [
  {
    title: "Intelligence",
    items: [
      { slug: "providers", label: "Providers" },
      { slug: "profiles", label: "LLM Profiles" },
      { slug: "agents", label: "Agents" },
      { slug: "graphs", label: "Graphs" },
    ],
  },
  {
    title: "Capabilities",
    items: [
      { slug: "toolsets", label: "Toolsets" },
      { slug: "tools", label: "Tools" },
      { slug: "collections", label: "Collections" },
      { slug: "templates", label: "Workspace Templates" },
    ],
  },
  {
    title: "Connections",
    items: [
      { slug: "channels", label: "Channels" },
      { slug: "triggers", label: "Triggers" },
      { slug: "web", label: "Web" },
    ],
  },
  {
    title: "Governance",
    items: [
      { slug: "approvals", label: "Approvals" },
      { slug: "secrets", label: "Secrets" },
    ],
  },
];

// Legacy slugs from the Phase-1 command palette keep working through a
// clean redirect instead of a dead link.
const LEGACY_REDIRECTS: Record<string, string> = {
  "approval-policies": "approvals",
  models: "profiles",
};

const ProvidersPage = lazy(() =>
  import("./intelligence/ProvidersPage").then((m) => ({
    default: m.ProvidersPage,
  })),
);
const ProfilesPage = lazy(() =>
  import("./intelligence/ProfilesPage").then((m) => ({
    default: m.ProfilesPage,
  })),
);
const AgentsPage = lazy(() =>
  import("./intelligence/AgentsPage").then((m) => ({ default: m.AgentsPage })),
);
const GraphsPage = lazy(() =>
  import("./intelligence/GraphsPage").then((m) => ({ default: m.GraphsPage })),
);
const ToolsetsPage = lazy(() =>
  import("./capabilities/ToolsetsPage").then((m) => ({
    default: m.ToolsetsPage,
  })),
);
const ToolsPage = lazy(() =>
  import("./capabilities/ToolsPage").then((m) => ({ default: m.ToolsPage })),
);
const CollectionsPage = lazy(() =>
  import("./capabilities/CollectionsPage").then((m) => ({
    default: m.CollectionsPage,
  })),
);
const TemplatesPage = lazy(() =>
  import("./capabilities/TemplatesPage").then((m) => ({
    default: m.TemplatesPage,
  })),
);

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

// The clean route-aware scaffold for surfaces that land in a later phase.
function PlatformScaffold({ title }: { title: string }) {
  return (
    <div className="flex max-w-[60ch] flex-col gap-2">
      <h1 className="text-[18px] font-semibold text-text">{title}</h1>
      <p className="text-[14px] text-text-secondary">
        This surface is being rebuilt for the new console. The classic console
        keeps working until it lands here.
      </p>
    </div>
  );
}

export function PlatformShell() {
  const location = useLocation();
  const activeSlug =
    location.pathname.replace(/^\/platform\/?/, "").split("/")[0] ?? "";

  const redirectTarget = LEGACY_REDIRECTS[activeSlug];
  // Preserve any sub-path after a legacy slug (e.g. /platform/models/:id).
  const remainder = location.pathname.split("/").slice(3).join("/");

  return (
    <div className="flex min-h-0 flex-1">
      <nav
        aria-label="Platform"
        className="w-[240px] shrink-0 overflow-y-auto border-r border-border-subtle bg-bg-1 p-3"
      >
        {GROUPS.map((group) => (
          <div key={group.title} className="mb-4">
            <p className="mb-1 px-2 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
              {group.title}
            </p>
            {group.items.map((item) => (
              <NavLink
                key={item.slug}
                to={`/platform/${item.slug}`}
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
        ))}
      </nav>
      <main className="min-w-0 flex-1 overflow-y-auto p-6">
        {redirectTarget ? (
          <Navigate
            to={`/platform/${redirectTarget}${remainder ? `/${remainder}` : ""}`}
            replace
          />
        ) : (
          <Suspense fallback={<PageFallback />}>
            <Routes>
              <Route
                index
                element={<Navigate to="/platform/providers" replace />}
              />
              <Route path="providers/*" element={<ProvidersPage />} />
              <Route path="profiles/*" element={<ProfilesPage />} />
              <Route path="agents/*" element={<AgentsPage />} />
              <Route path="graphs/*" element={<GraphsPage />} />
              <Route path="toolsets/*" element={<ToolsetsPage />} />
              <Route path="tools/*" element={<ToolsPage />} />
              <Route path="collections/*" element={<CollectionsPage />} />
              <Route path="templates/*" element={<TemplatesPage />} />
              <Route
                path="channels"
                element={<PlatformScaffold title="Channels" />}
              />
              <Route
                path="triggers"
                element={<PlatformScaffold title="Triggers" />}
              />
              <Route path="web" element={<PlatformScaffold title="Web" />} />
              <Route
                path="approvals"
                element={<PlatformScaffold title="Approvals" />}
              />
              <Route
                path="secrets"
                element={<PlatformScaffold title="Secrets" />}
              />
              <Route
                path="*"
                element={<Navigate to="/platform/providers" replace />}
              />
            </Routes>
          </Suspense>
        )}
      </main>
    </div>
  );
}
