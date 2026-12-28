import { lazy, Suspense } from "react";
import {
  Maximize2,
  Minimize2,
  PanelLeft,
  PanelRight,
  Search,
  Terminal,
} from "lucide-react";
import { Button, Kbd, Tooltip } from "@/components/ui";
import { usePaletteStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";

// The workspace switcher loads on demand: its radix menu machinery never
// rides the first paint.
const WorkspaceSwitcher = lazy(() =>
  import("./WorkspaceSwitcher").then((m) => ({
    default: m.WorkspaceSwitcher,
  })),
);

// The 44px top header. Studio-only controls (rail toggle, workspace
// switcher, focus mode, terminal, right panel) stand down outside Studio.
export function Topbar({ studio }: { studio: boolean }) {
  const leftRailOpen = usePreferences((s) => s.leftRailOpen);
  const rightPanelOpen = usePreferences((s) => s.rightPanelOpen);
  const focusMode = usePreferences((s) => s.focusMode);
  const terminalOpen = usePreferences((s) => s.terminalOpen);
  const prefs = usePreferences.getState();

  const paletteOpen = usePaletteStore((s) => s.open);
  const macKeys =
    typeof navigator !== "undefined" &&
    /Mac|iPhone|iPad/.test(navigator.userAgent);

  return (
    <header className="flex h-[44px] shrink-0 items-center gap-2 border-b border-border-subtle bg-bg-1 px-2 sm:h-11">
      {studio ? (
        <>
          <Tooltip content="Toggle workspace sidebar" side="bottom">
            <Button
              variant="ghost"
              size="icon"
              aria-label="Toggle workspace sidebar"
              aria-pressed={leftRailOpen}
              onClick={() => prefs.setLeftRailOpen(!leftRailOpen)}
            >
              <PanelLeft aria-hidden="true" size={16} />
            </Button>
          </Tooltip>
          <Suspense fallback={<span className="block h-8 w-[120px]" />}>
            <WorkspaceSwitcher />
          </Suspense>
        </>
      ) : (
        <span className="w-2" />
      )}

      <div className="mx-auto min-w-0">
        <button
          type="button"
          aria-haspopup="dialog"
          aria-expanded={paletteOpen}
          onClick={() => usePaletteStore.getState().setOpen(true)}
          className="flex h-[44px] min-w-[44px] items-center justify-center gap-2 rounded-md border border-border-control bg-bg-2 px-3 text-[13px] text-text-muted hover:bg-bg-hover hover:text-text sm:h-8 sm:min-w-0"
        >
          {/* The sr-only label keeps the name present when the visible
              text is hidden below 640px; at >= 640px the accessible name
              contains the visible text, so axe's label-content-name rule
              is satisfied at every width. */}
          <span className="sr-only">Open command palette</span>
          <Search aria-hidden="true" size={14} />
          <span className="hidden sm:inline">
            Search sessions, files, platform...
          </span>
          <Kbd className="ml-2 hidden sm:inline-flex">
            {macKeys ? "⌘K" : "Ctrl K"}
          </Kbd>
        </button>
      </div>

      {studio ? (
        <div className="flex items-center gap-1">
          <Tooltip
            content={focusMode ? "Exit focus mode" : "Enter focus mode"}
            side="bottom"
          >
            <Button
              variant="ghost"
              size="icon"
              aria-label={focusMode ? "Exit focus mode" : "Enter focus mode"}
              aria-pressed={focusMode}
              className="max-md:hidden"
              onClick={() => usePreferences.getState().toggleFocusMode()}
            >
              {focusMode ? (
                <Minimize2 aria-hidden="true" size={16} />
              ) : (
                <Maximize2 aria-hidden="true" size={16} />
              )}
            </Button>
          </Tooltip>
          <Tooltip content="Toggle terminal" side="bottom">
            <Button
              variant="ghost"
              size="icon"
              aria-label="Toggle terminal"
              aria-pressed={terminalOpen}
              className="max-md:hidden"
              onClick={() =>
                usePreferences.getState().setTerminalOpen(!terminalOpen)
              }
            >
              <Terminal aria-hidden="true" size={16} />
            </Button>
          </Tooltip>
          <Tooltip
            content="Toggle files, subscriptions and audit panel"
            side="bottom"
          >
            <Button
              variant="ghost"
              size="icon"
              aria-label="Toggle files, subscriptions and audit panel"
              aria-pressed={rightPanelOpen}
              onClick={() => prefs.setRightPanelOpen(!rightPanelOpen)}
            >
              <PanelRight aria-hidden="true" size={16} />
            </Button>
          </Tooltip>
        </div>
      ) : (
        <span className="w-2" />
      )}
    </header>
  );
}
