import { create } from "zustand";

export type ThemeChoice = "light" | "dark" | "system";
export type RightPanelTab = "files" | "audit" | "subscriptions";
export type TodoListKind = "workspace" | "session";

// Layout bounds: every clamp lives here so no caller can invent a width.
export const LEFT_RAIL_MIN = 220;
export const LEFT_RAIL_MAX = 360;
export const RIGHT_PANEL_MIN = 220;
export const RIGHT_PANEL_MAX = 380;
export const TERMINAL_MIN = 120;
export const TERMINAL_MAX = 520;

const LAYOUT_KEY = "primer.next.layout";
const TWEAKS_KEY = "primer.tweaks";

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function prefersLight(): boolean {
  return (
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: light)").matches
  );
}

function readStoredTheme(): ThemeChoice {
  try {
    const raw = window.localStorage.getItem(TWEAKS_KEY);
    const theme = raw ? (JSON.parse(raw) as { theme?: string }).theme : null;
    return theme === "light" || theme === "dark" ? theme : "system";
  } catch {
    return "system";
  }
}

// Mirror the choice into the key public/theme-init.js reads, flash-free:
// "system" writes null so the pre-paint script falls back to the OS.
function mirrorTweaks(choice: ThemeChoice): void {
  try {
    window.localStorage.setItem(
      TWEAKS_KEY,
      JSON.stringify({ theme: choice === "system" ? null : choice }),
    );
  } catch {
    // Storage full or blocked: the DOM theme still applies this session.
  }
}

function applyToDocument(choice: ThemeChoice): void {
  const resolved =
    choice === "system" ? (prefersLight() ? "light" : "dark") : choice;
  document.documentElement.setAttribute("data-theme", resolved);
}

interface LayoutSnapshot {
  leftRailOpen: boolean;
  leftRailWidth: number;
  rightPanelOpen: boolean;
  rightPanelWidth: number;
  rightPanelTab: RightPanelTab;
  terminalOpen: boolean;
  terminalHeight: number;
  focusMode: boolean;
  // null: the person never folded it, so the panel decides by its width.
  todoFolded: Record<TodoListKind, boolean | null>;
}

interface PreferencesState extends LayoutSnapshot {
  themeChoice: ThemeChoice;
  // Workspace navigation. expandedWorkspaceIds is COMPLETELY SEPARATE from
  // activeWorkspaceId: expanding a tree row never hijacks the active one.
  activeWorkspaceId: string | null;
  expandedWorkspaceIds: Record<string, boolean>;
  // The tree rows a person opened or closed; the rest keep the default.
  openedSessionIds: Record<string, boolean>;
  // Transient memory of the pre-focus open states (never persisted).
  preFocus: { leftRailOpen: boolean; rightPanelOpen: boolean } | null;

  setThemeChoice: (choice: ThemeChoice, username?: string | null) => void;
  restoreThemeFor: (username: string) => void;
  setLeftRailOpen: (open: boolean) => void;
  setLeftRailWidth: (width: number) => void;
  setRightPanelOpen: (open: boolean) => void;
  setRightPanelWidth: (width: number) => void;
  setRightPanelTab: (tab: RightPanelTab) => void;
  setTerminalOpen: (open: boolean) => void;
  setTerminalHeight: (height: number) => void;
  toggleFocusMode: () => void;
  setTodoFolded: (list: TodoListKind, folded: boolean) => void;
  setActiveWorkspace: (id: string | null) => void;
  toggleWorkspaceExpanded: (id: string) => void;
  setSessionOpened: (id: string, open: boolean) => void;
}

function readStoredLayout(): Partial<LayoutSnapshot> {
  try {
    const raw = window.localStorage.getItem(LAYOUT_KEY);
    return raw ? (JSON.parse(raw) as Partial<LayoutSnapshot>) : {};
  } catch {
    return {};
  }
}

// Defaults depend on the viewport: the right panel stays shut below 1360px
// so 1280px laptops get full breathing room.
function defaultLayout(): LayoutSnapshot {
  const wide = typeof window.innerWidth === "number" ? window.innerWidth : 1600;
  return {
    leftRailOpen: wide >= 1024,
    leftRailWidth: 260,
    rightPanelOpen: wide >= 1360,
    rightPanelWidth: 260,
    rightPanelTab: "files",
    terminalOpen: false,
    terminalHeight: 260,
    focusMode: false,
    todoFolded: { workspace: null, session: null },
  };
}

const stored = readStoredLayout();
const fallback = defaultLayout();

export const usePreferences = create<PreferencesState>((set, get) => ({
  themeChoice: readStoredTheme(),
  leftRailOpen: stored.leftRailOpen ?? fallback.leftRailOpen,
  leftRailWidth: clamp(
    stored.leftRailWidth ?? fallback.leftRailWidth,
    LEFT_RAIL_MIN,
    LEFT_RAIL_MAX,
  ),
  rightPanelOpen: stored.rightPanelOpen ?? fallback.rightPanelOpen,
  rightPanelWidth: clamp(
    stored.rightPanelWidth ?? fallback.rightPanelWidth,
    RIGHT_PANEL_MIN,
    RIGHT_PANEL_MAX,
  ),
  rightPanelTab:
    stored.rightPanelTab === "audit" || stored.rightPanelTab === "subscriptions"
      ? stored.rightPanelTab
      : "files",
  terminalOpen: stored.terminalOpen ?? false,
  terminalHeight: clamp(
    stored.terminalHeight ?? fallback.terminalHeight,
    TERMINAL_MIN,
    TERMINAL_MAX,
  ),
  focusMode: stored.focusMode ?? false,
  todoFolded: {
    workspace: stored.todoFolded?.workspace ?? null,
    session: stored.todoFolded?.session ?? null,
  },
  activeWorkspaceId: null,
  expandedWorkspaceIds: {},
  openedSessionIds: {},
  preFocus: null,

  setThemeChoice: (choice, username) => {
    set({ themeChoice: choice });
    applyToDocument(choice);
    mirrorTweaks(choice);
    if (username) {
      try {
        window.localStorage.setItem(`primer.theme.${username}`, choice);
      } catch {
        // Same storage-bound case as mirrorTweaks.
      }
    }
  },

  // AuthGate calls this once the username is known: a per-user saved choice
  // wins over whatever this browser's generic key holds.
  restoreThemeFor: (username) => {
    let saved: string | null = null;
    try {
      saved = window.localStorage.getItem(`primer.theme.${username}`);
    } catch {
      saved = null;
    }
    const choice: ThemeChoice =
      saved === "light" || saved === "dark" || saved === "system"
        ? saved
        : get().themeChoice;
    set({ themeChoice: choice });
    applyToDocument(choice);
    mirrorTweaks(choice);
  },

  setLeftRailOpen: (open) => set({ leftRailOpen: open }),
  setLeftRailWidth: (width) =>
    set({ leftRailWidth: clamp(width, LEFT_RAIL_MIN, LEFT_RAIL_MAX) }),
  setRightPanelOpen: (open) => set({ rightPanelOpen: open }),
  setRightPanelWidth: (width) =>
    set({ rightPanelWidth: clamp(width, RIGHT_PANEL_MIN, RIGHT_PANEL_MAX) }),
  setRightPanelTab: (tab) => set({ rightPanelTab: tab }),
  setTerminalOpen: (open) => set({ terminalOpen: open }),
  setTerminalHeight: (height) =>
    set({ terminalHeight: clamp(height, TERMINAL_MIN, TERMINAL_MAX) }),

  // Focus mode collapses both sidebars and remembers what was open, so
  // toggling off restores exactly the prior arrangement.
  toggleFocusMode: () => {
    const s = get();
    if (s.focusMode) {
      const prior = s.preFocus ?? { leftRailOpen: true, rightPanelOpen: true };
      set({
        focusMode: false,
        preFocus: null,
        leftRailOpen: prior.leftRailOpen,
        rightPanelOpen: prior.rightPanelOpen,
      });
    } else {
      set({
        focusMode: true,
        preFocus: {
          leftRailOpen: s.leftRailOpen,
          rightPanelOpen: s.rightPanelOpen,
        },
        leftRailOpen: false,
        rightPanelOpen: false,
      });
    }
  },

  setTodoFolded: (list, folded) =>
    set((s) => ({ todoFolded: { ...s.todoFolded, [list]: folded } })),

  setActiveWorkspace: (id) => set({ activeWorkspaceId: id }),

  // Pure tree state: never touches activeWorkspaceId.
  toggleWorkspaceExpanded: (id) =>
    set((s) => ({
      expandedWorkspaceIds: {
        ...s.expandedWorkspaceIds,
        [id]: !s.expandedWorkspaceIds[id],
      },
    })),
  setSessionOpened: (id, open) =>
    set((s) => ({ openedSessionIds: { ...s.openedSessionIds, [id]: open } })),
}));

// One subscriber persists the layout slice on every change.
usePreferences.subscribe((state) => {
  const snapshot: LayoutSnapshot = {
    leftRailOpen: state.leftRailOpen,
    leftRailWidth: state.leftRailWidth,
    rightPanelOpen: state.rightPanelOpen,
    rightPanelWidth: state.rightPanelWidth,
    rightPanelTab: state.rightPanelTab,
    terminalOpen: state.terminalOpen,
    terminalHeight: state.terminalHeight,
    focusMode: state.focusMode,
    todoFolded: state.todoFolded,
  };
  try {
    window.localStorage.setItem(LAYOUT_KEY, JSON.stringify(snapshot));
  } catch {
    // Storage blocked: layout still applies for this session.
  }
});

// Apply the stored theme to the DOM at module load, and keep following the
// OS while the choice is "system".
applyToDocument(usePreferences.getState().themeChoice);
if (typeof window.matchMedia === "function") {
  const mql = window.matchMedia("(prefers-color-scheme: light)");
  const onChange = () => {
    if (usePreferences.getState().themeChoice === "system") {
      applyToDocument("system");
    }
  };
  if (typeof mql.addEventListener === "function") {
    mql.addEventListener("change", onChange);
  }
}
