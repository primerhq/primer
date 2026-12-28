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
const PlatformShell = lazy(() =>
  import("@/features/platform/PlatformShell").then((m) => ({
    default: m.PlatformShell,
  })),
);
const SystemShell = lazy(() =>
  import("@/features/system/SystemShell").then((m) => ({
    default: m.SystemShell,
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

// The mobile bottom navigation loads on demand: desktop cold boot pays
// zero bytes for it, and phones get the thumb-zone bar a moment later.
const MobileBottomNavLazy = lazy(() =>
  import("@/features/shell/MobileBottomNav").then((m) => ({
    default: m.MobileBottomNav,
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
// the studio-only bindings. The area shells render directly: a nested
// <Routes> here would match the REMAINDER of the outer /studio/* splat,
// not the absolute paths, so conditional rendering is the correct shape.
function ConsoleShell() {
  const { isAdmin } = useAuth();
  const location = useLocation();
  const studio = location.pathname.startsWith("/studio");
  const platform = location.pathname.startsWith("/platform");
  useGlobalShortcuts(studio);

  // `relative` keeps absolutely placed content (the screen-reader labels of a
  // long list) inside the frame: without it Firefox scrolls the page past it.
  return (
    <div className="relative flex h-dvh overflow-hidden bg-bg text-text">
      <ActivityBar isAdmin={isAdmin} />
      {/* The bottom padding reserves the fixed mobile nav's thumb-zone
          height (plus the safe area) so content never hides under it;
          desktop pays nothing. */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col pb-[calc(56px+env(safe-area-inset-bottom))] md:pb-0">
        <Topbar studio={studio} />
        {studio ? (
          <Suspense fallback={<StudioFallback />}>
            <StudioLayout />
          </Suspense>
        ) : platform ? (
          <Suspense fallback={null}>
            <PlatformShell />
          </Suspense>
        ) : (
          <Suspense fallback={null}>
            <SystemShell />
          </Suspense>
        )}
      </div>
      <Suspense fallback={null}>
        <MobileBottomNavLazy />
      </Suspense>
    </div>
  );
}

// The SPA router. basename matches the server's /console mount; the
// gate wraps the routes so the auth screen replaces the whole app. The
// dialogs and palette live INSIDE the gate: mounted outside it they would
// fire their first reads (GET /v1/workspaces) before login and Ctrl+K
// would open the palette over the login and setup screens. The toast host
// stays outside so login and session-expired toasts remain visible.
export function App() {
  return (
    <BrowserRouter basename="/console">
      <AuthGate>
        <Routes>
          <Route path="/" element={<Navigate to="/studio" replace />} />
          <Route path="/studio/*" element={<ConsoleShell />} />
          <Route path="/platform/*" element={<ConsoleShell />} />
          <Route path="/system/*" element={<ConsoleShell />} />
          <Route path="*" element={<Navigate to="/studio" replace />} />
        </Routes>
        <Suspense fallback={null}>
          <CreateSessionDialog />
          <CreateWorkspaceDialog />
          <CommandPalette />
        </Suspense>
      </AuthGate>
      <ToastHost />
    </BrowserRouter>
  );
}
