import { useEffect } from "react";
import { useDialogStore, usePaletteStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";

// The focus guards every global shortcut obeys. A terminal (xterm) owns
// the keyboard while focused: no global shortcut may steal its keys.
export function isTerminalFocused(): boolean {
  return (
    document.activeElement?.closest(".xterm, [data-terminal-root]") != null
  );
}

export function isEditableFocused(): boolean {
  const el = document.activeElement;
  if (!el) return false;
  const tag = el.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    (el instanceof HTMLElement && el.isContentEditable)
  );
}

// The ONE place global keyboard shortcuts are registered. `studio` gates
// the studio-only shortcuts (terminal, focus mode); the rest work anywhere.
export function useGlobalShortcuts(studio: boolean): void {
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent): void => {
      const mod = e.metaKey || e.ctrlKey;
      if (isTerminalFocused()) return;

      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        usePaletteStore.getState().toggle();
        return;
      }
      if (!studio) return;
      if (mod && e.key.toLowerCase() === "j") {
        e.preventDefault();
        const prefs = usePreferences.getState();
        prefs.setTerminalOpen(!prefs.terminalOpen);
        return;
      }
      if (mod && e.key === "\\") {
        e.preventDefault();
        usePreferences.getState().toggleFocusMode();
        return;
      }
      if (e.altKey && !e.metaKey && !e.ctrlKey && e.key.toLowerCase() === "n") {
        // Alt+N also stands down inside any editable control.
        if (isEditableFocused()) return;
        e.preventDefault();
        useDialogStore.getState().setSessionDialogOpen(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [studio]);
}
