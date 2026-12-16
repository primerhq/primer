import { NavLink, Route, Routes, useLocation } from "react-router-dom";
import { cn } from "@/lib/cn";

// The Platform area: a 4-group, 12-item sidebar matching the target IA.
// Every item routes to a clean scaffold; the real surfaces land in
// Phase 4. The sidebar itself is route-aware (active item highlighted).
const GROUPS: Array<{
  title: string;
  items: Array<{ slug: string; label: string }>;
}> = [
  {
    title: "Build",
    items: [
      { slug: "agents", label: "Agents" },
      { slug: "graphs", label: "Graphs" },
    ],
  },
  {
    title: "Connect",
    items: [
      { slug: "toolsets", label: "Toolsets" },
      { slug: "providers", label: "Providers" },
      { slug: "profiles", label: "LLM Profiles" },
      { slug: "models", label: "Models" },
    ],
  },
  {
    title: "Run",
    items: [
      { slug: "triggers", label: "Triggers" },
      { slug: "channels", label: "Channels" },
    ],
  },
  {
    title: "Govern",
    items: [
      { slug: "collections", label: "Collections" },
      { slug: "approval-policies", label: "Approval Policies" },
      { slug: "secrets", label: "Secrets" },
      { slug: "templates", label: "Workspace Templates" },
    ],
  },
];

export function PlatformPlaceholderShell() {
  const location = useLocation();
  const activeSlug = location.pathname.replace(/^\/platform\/?/, "");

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
        <Routes>
          <Route index element={<PlatformScaffold title="Platform" />} />
          {GROUPS.flatMap((group) =>
            group.items.map((item) => (
              <Route
                key={item.slug}
                path={item.slug}
                element={<PlatformScaffold title={item.label} />}
              />
            )),
          )}
          <Route path="*" element={<PlatformScaffold title="Platform" />} />
        </Routes>
      </main>
    </div>
  );
}

// The clean route-aware scaffold every Platform item shows until Phase 4.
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
