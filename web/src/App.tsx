import { lazy, Suspense } from "react";
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { Skeleton, ToastHost } from "@/components/ui";
import { AuthGate } from "@/features/auth/AuthGate";
import { useAuth } from "@/features/auth/useAuth";
import { ActivityBar } from "@/features/shell/ActivityBar";
import { Topbar } from "@/features/shell/Topbar";
import { useGlobalShortcuts } from "@/features/shell/useGlobalShortcuts";

// Interaction-gated surfaces load on demand: the first paint carries the
// shell only, and the dialogs, palette and placeholder areas arrive when
// something asks for them. The studio's three-column layout loads on
// demand too: its skeleton covers the chunk fetch.
const StudioLayout = lazy(() =>
  import("@/features/studio/StudioLayout").then((m) => ({
    default: m.StudioLayout,
  })),
);
const PlatformPlaceholderShell = lazy(() =>
  import("@/features/shell/PlatformPlaceholderShell").then((m) => ({
    default: m.PlatformPlaceholderShell,
  })),
);
const SystemPlaceholderShell = lazy(() =>
  import("@/features/shell/SystemPlaceholderShell").then((m) => ({
    default: m.SystemPlaceholderShell,
  })),
);
const CreateSessionDialog = lazy(() =>
  import("@/features/studio/CreateSessionDialog").then((m) => ({
    default: m.CreateSessionDialog,
  })),
);
const CreateWorkspaceDialog = lazy(() =>
  import("@/features/studio/CreateWorkspaceDialog").then((m) => ({
    default: m.CreateWorkspaceDialog,
  })),
);
const CommandPalette = lazy(() =>
  import("@/features/palette/CommandPalette").then((m) => ({
    default: m.CommandPalette,
  })),
);

// The calm placeholder behind the studio layout chunk.
function StudioFallback() {
  return (
    <section
      aria-label="Loading studio"
      className="flex min-h-0 flex-1 flex-col gap-3 p-6"
    >
      <Skeleton className="h-6 w-64" />
      <Skeleton className="h-4 w-96" />
      <Skeleton className="h-24 w-full" />
    </section>
  );
}

// The authenticated chrome: activity rail, topbar, and the routed area.
// Global shortcuts are registered here once, with the studio flag gating
// the studio-only bindings.
function ConsoleShell() {
  const { isAdmin } = useAuth();
  const location = useLocation();
  const studio = location.pathname.startsWith("/studio");
  useGlobalShortcuts(studio);

  return (
    <div className="flex h-dvh overflow-hidden bg-bg text-text">
      <ActivityBar isAdmin={isAdmin} />
      <div className="flex min-w-0 flex-1 flex-col">
        <Topbar studio={studio} />
        <Routes>
          <Route
            path="/studio/*"
            element={
              <Suspense fallback={<StudioFallback />}>
                <StudioLayout />
              </Suspense>
            }
          />
          <Route
            path="/platform/*"
            element={
              <Suspense fallback={null}>
                <PlatformPlaceholderShell />
              </Suspense>
            }
          />
          <Route
            path="/system/*"
            element={
              <Suspense fallback={null}>
                <SystemPlaceholderShell />
              </Suspense>
            }
          />
        </Routes>
      </div>
    </div>
  );
}

// The SPA router. basename matches the server's /console-next mount; the
// gate wraps the routes so the auth screen replaces the whole app, and
// the dialogs, palette and toast host live once, outside the routes.
export function App() {
  return (
    <BrowserRouter basename="/console-next">
      <AuthGate>
        <Routes>
          <Route path="/" element={<Navigate to="/studio" replace />} />
          <Route path="/studio/*" element={<ConsoleShell />} />
          <Route path="/platform/*" element={<ConsoleShell />} />
          <Route path="/system/*" element={<ConsoleShell />} />
          <Route path="*" element={<Navigate to="/studio" replace />} />
        </Routes>
      </AuthGate>
      <Suspense fallback={null}>
        <CreateSessionDialog />
        <CreateWorkspaceDialog />
        <CommandPalette />
      </Suspense>
      <ToastHost />
    </BrowserRouter>
  );
}
