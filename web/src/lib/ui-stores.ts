import { create } from "zustand";

// One open-state store for the command palette, so the global shortcut
// manager and the topbar trigger toggle the same thing.
interface PaletteState {
  open: boolean;
  setOpen: (open: boolean) => void;
  toggle: () => void;
}

export const usePaletteStore = create<PaletteState>((set) => ({
  open: false,
  setOpen: (open) => set({ open }),
  toggle: () => set((s) => ({ open: !s.open })),
}));

// The two create dialogs live in the studio layout; the palette's actions
// and Alt+N open them through this store, so they never need to know
// where they are mounted.
interface DialogState {
  sessionDialogOpen: boolean;
  workspaceDialogOpen: boolean;
  setSessionDialogOpen: (open: boolean) => void;
  setWorkspaceDialogOpen: (open: boolean) => void;
}

export const useDialogStore = create<DialogState>((set) => ({
  sessionDialogOpen: false,
  workspaceDialogOpen: false,
  setSessionDialogOpen: (open) => set({ sessionDialogOpen: open }),
  setWorkspaceDialogOpen: (open) => set({ workspaceDialogOpen: open }),
}));

// True while a splitter is dragged: panel width transitions stand down so
// the panel tracks the pointer exactly, and resume when the drag ends.
interface ResizeState {
  resizing: boolean;
  setResizing: (resizing: boolean) => void;
}

export const useResizeStore = create<ResizeState>((set) => ({
  resizing: false,
  setResizing: (resizing) => set({ resizing }),
}));
