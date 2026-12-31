import { lazy, Suspense } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { NavLink } from "react-router-dom";
import {
  AppWindow,
  BookOpen,
  Bot,
  Boxes,
  FolderOpen,
  Globe,
  Hammer,
  KeyRound,
  MessageSquare,
  Plug,
  ShieldCheck,
  Sliders,
  Workflow,
  Wrench,
  Zap,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { SectionSwitcher } from "@/features/shell/SectionSwitcher";
import { StoredSecretsNotice } from "@/features/system/StoredSecretsNotice";

// The Platform area: a clean 4-group, 15-item sidebar. Every surface is
// lazy-loaded so the cold-boot entry bundle stays small; the fallback is
// a skeleton, never a bare "Loading..." string.
const GROUPS: Array<{
  title: string;
  items: Array<{ slug: string; label: string; icon: LucideIcon }>;
}> = [
  {
    title: "Intelligence",
    items: [
      { slug: "providers", label: "Providers", icon: Plug },
      { slug: "profiles", label: "LLM Profiles", icon: Sliders },
      { slug: "agents", label: "Agents", icon: Bot },
      { slug: "graphs", label: "Graphs", icon: Workflow },
    ],
  },
  {
    title: "Capabilities",
    items: [
      { slug: "toolsets", label: "Toolsets", icon: Wrench },
      { slug: "tools", label: "Tools", icon: Hammer },
      { slug: "collections", label: "Collections", icon: Boxes },
      { slug: "templates", label: "Workspace Templates", icon: BookOpen },
      { slug: "files", label: "Stored Files", icon: FolderOpen },
      { slug: "artifacts", label: "Artifacts", icon: AppWindow },
    ],
  },
  {
    title: "Connections",
    items: [
      { slug: "channels", label: "Channels", icon: MessageSquare },
      { slug: "triggers", label: "Triggers", icon: Zap },
      { slug: "web", label: "Web", icon: Globe },
    ],
  },
  {
    title: "Governance",
    items: [
      { slug: "approvals", label: "Approvals", icon: ShieldCheck },
      { slug: "secrets", label: "Secrets", icon: KeyRound },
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
const FilesPage = lazy(() =>
  import("./files/FilesPage").then((m) => ({ default: m.FilesPage })),
);
const ArtifactsPage = lazy(() =>
  import("./artifacts/ArtifactsPage").then((m) => ({
    default: m.ArtifactsPage,
  })),
);
const ChannelsPage = lazy(() =>
  import("./connections/ChannelsPage").then((m) => ({
    default: m.ChannelsPage,
  })),
);
const TriggersPage = lazy(() =>
  import("./connections/TriggersPage").then((m) => ({
    default: m.TriggersPage,
  })),
);
const WebSettingsPage = lazy(() =>
  import("./connections/WebSettingsPage").then((m) => ({
    default: m.WebSettingsPage,
  })),
);
const ApprovalsPage = lazy(() =>
  import("./governance/ApprovalsPage").then((m) => ({
    default: m.ApprovalsPage,
  })),
);
const SecretsPage = lazy(() =>
  import("./governance/SecretsPage").then((m) => ({
    default: m.SecretsPage,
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
        className="hidden w-[240px] shrink-0 overflow-y-auto border-r border-border-subtle bg-bg-1 p-3 md:block"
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
                <item.icon aria-hidden="true" size={15} className="shrink-0" />
                {item.label}
              </NavLink>
            ))}
          </div>
        ))}
      </nav>
      <main className="flex min-h-0 min-w-0 flex-1 flex-col">
        <SectionSwitcher
          ariaLabel="Platform"
          groups={GROUPS}
          activeSlug={activeSlug}
          basePath="/platform"
        />
        <div className="min-h-0 flex-1 overflow-y-auto p-6">
          <StoredSecretsNotice />
          {/* As high as the window for a page whose parts scroll on their own. */}
          <div className="mx-auto flex min-h-0 w-full max-w-[1380px] flex-1 flex-col md:has-[[data-fills-page]]:h-full">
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
                  <Route path="files/*" element={<FilesPage />} />
                  <Route path="artifacts/*" element={<ArtifactsPage />} />
                  <Route path="channels/*" element={<ChannelsPage />} />
                  <Route path="triggers/*" element={<TriggersPage />} />
                  <Route path="web" element={<WebSettingsPage />} />
                  <Route path="approvals" element={<ApprovalsPage />} />
                  <Route path="secrets" element={<SecretsPage />} />
                  <Route
                    path="*"
                    element={<Navigate to="/platform/providers" replace />}
                  />
                </Routes>
              </Suspense>
            )}
          </div>
        </div>
      </main>
    </div>
  );
}
