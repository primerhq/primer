// The document tab store: at most TWO side-by-side groups (a full-width
// group, or a split pair). Tabs are identified by (kind, workspaceId, ref):
// opening the same identity twice activates the existing tab instead of
// creating a duplicate. Preview tabs (opened by a single click) are replaced
// by the next preview open and persist once promoted (double-click, an edit,
// or an explicit promote). Persisted under `primer.next.tabs` so a reload
// restores the open documents.
import { create } from "zustand";

export type DocKind =
  "session" | "file" | "diff" | "wiki" | "canvas" | "audit" | "graph";

export interface TabItem {
  id: string;
  kind: DocKind;
  workspaceId: string;
  ref: string;
  title: string;
  preview?: boolean;
  dirty?: boolean;
}

export interface TabGroup {
  id: string;
  tabs: TabItem[];
  activeTabId: string | null;
}

export interface OpenTabOptions {
  /** Promote (pin) the tab instead of opening it as a preview. */
  promote?: boolean;
  /** The group to open/activate in; defaults to the first group. */
  groupId?: string;
}

const STORAGE_KEY = "primer.next.tabs";
const MAX_GROUPS = 2;

let idCounter = 0;
function nextTabId(): string {
  idCounter += 1;
  return `tab-${Date.now().toString(36)}-${idCounter}`;
}

function tabIdentity(
  tab: Pick<TabItem, "kind" | "workspaceId" | "ref">,
): string {
  return `${tab.kind}:${tab.workspaceId}:${tab.ref}`;
}

function sameIdentity(
  a: Pick<TabItem, "kind" | "workspaceId" | "ref">,
  b: Pick<TabItem, "kind" | "workspaceId" | "ref">,
): boolean {
  return tabIdentity(a) === tabIdentity(b);
}

function findTab(
  groups: TabGroup[],
  identity: string,
): { group: TabGroup; tab: TabItem } | null {
  for (const group of groups) {
    for (const tab of group.tabs) {
      if (tabIdentity(tab) === identity) return { group, tab };
    }
  }
  return null;
}

// Drop a group that ran out of tabs; the split layout always keeps the first
// group alive even when empty (its tab bar stays visible), but a SECOND group
// with no tabs closes itself so the layout never shows a dead split.
function pruneEmptyGroups(groups: TabGroup[]): TabGroup[] {
  const out = groups.filter((g, i) => i === 0 || g.tabs.length > 0);
  return out.slice(0, MAX_GROUPS);
}

function readStored(): TabGroup[] | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw == null) return null;
    const parsed = JSON.parse(raw) as { groups?: TabGroup[] };
    if (!Array.isArray(parsed.groups) || parsed.groups.length === 0) {
      return null;
    }
    // Validate the shape hard: a corrupt stored blob must not take the app
    // down with it.
    const groups: TabGroup[] = [];
    for (const g of parsed.groups.slice(0, MAX_GROUPS)) {
      if (typeof g?.id !== "string" || !Array.isArray(g?.tabs)) continue;
      const tabs = g.tabs.filter(
        (t) =>
          typeof t?.id === "string" &&
          typeof t?.kind === "string" &&
          typeof t?.workspaceId === "string" &&
          typeof t?.ref === "string",
      );
      const activeId =
        typeof g.activeTabId === "string" &&
        tabs.some((t) => t.id === g.activeTabId)
          ? g.activeTabId
          : (tabs[0]?.id ?? null);
      groups.push({ id: g.id, tabs, activeTabId: activeId });
    }
    return groups.length > 0 ? groups : null;
  } catch {
    return null;
  }
}

function initialGroups(): TabGroup[] {
  return readStored() ?? [{ id: "g1", tabs: [], activeTabId: null }];
}

interface TabsState {
  groups: TabGroup[];

  openTab: (tab: TabItem, opts?: OpenTabOptions) => void;
  promoteTab: (groupId: string, tabId: string) => void;
  closeTab: (groupId: string, tabId: string) => void;
  closeOtherTabs: (groupId: string, tabId: string) => void;
  setActiveTab: (groupId: string, tabId: string) => void;
  setTabDirty: (tabId: string, dirty: boolean) => void;
  setTabTitle: (tabId: string, title: string) => void;
  splitRight: (groupId: string, tabId: string) => void;
}

export const useTabsStore = create<TabsState>((set) => ({
  groups: initialGroups(),

  openTab: (tab, opts) => {
    set((state) => {
      const identity = tabIdentity(tab);
      const existing = findTab(state.groups, identity);
      const targetGroupId = opts?.groupId ?? state.groups[0]?.id ?? "g1";

      if (existing != null) {
        // The identity is already open: activate it, moving it into the
        // target group when it lives elsewhere. Promote wins over preview.
        const promote = opts?.promote === true;
        let groups = state.groups;
        if (existing.group.id !== targetGroupId) {
          groups = groups.map((g) => {
            if (g.id === existing.group.id) {
              return {
                ...g,
                tabs: g.tabs.filter((t) => t.id !== existing.tab.id),
                activeTabId:
                  g.activeTabId === existing.tab.id
                    ? (g.tabs.filter((t) => t.id !== existing.tab.id)[0]?.id ??
                      null)
                    : g.activeTabId,
              };
            }
            return g;
          });
        }
        groups = groups.map((g) => {
          if (g.id !== targetGroupId) return g;
          const moved = existing.tab;
          const tabs = g.tabs.some((t) => t.id === moved.id)
            ? g.tabs
            : [...g.tabs, moved];
          return {
            ...g,
            tabs: tabs.map((t) =>
              t.id === moved.id
                ? { ...t, preview: promote ? false : t.preview }
                : t,
            ),
            activeTabId: moved.id,
          };
        });
        return { groups: pruneEmptyGroups(groups) };
      }

      // A new identity. A preview open replaces the group's existing preview
      // tab (the classic single-click-follows-you behavior); a promoted open
      // never evicts.
      const asPreview = opts?.promote !== true;
      const target =
        state.groups.find((g) => g.id === targetGroupId) ?? state.groups[0];
      if (target == null) {
        return {
          groups: [
            {
              id: "g1",
              tabs: [{ ...tab, preview: asPreview }],
              activeTabId: tab.id,
            },
          ],
        };
      }
      const groups = state.groups.map((g) => {
        if (g.id !== target.id) return g;
        const tabs = asPreview
          ? g.tabs.filter((t) => !t.preview || sameIdentity(t, tab))
          : g.tabs;
        const kept = tabs.some((t) => t.id === tab.id)
          ? tabs
          : [...tabs, { ...tab, preview: asPreview }];
        return { ...g, tabs: kept, activeTabId: tab.id };
      });
      return { groups: pruneEmptyGroups(groups) };
    });
  },

  promoteTab: (groupId, tabId) => {
    set((state) => ({
      groups: state.groups.map((g) =>
        g.id !== groupId
          ? g
          : {
              ...g,
              tabs: g.tabs.map((t) =>
                t.id === tabId ? { ...t, preview: false } : t,
              ),
            },
      ),
    }));
  },

  closeTab: (groupId, tabId) => {
    set((state) => {
      const groups = state.groups.map((g) => {
        if (g.id !== groupId) return g;
        const idx = g.tabs.findIndex((t) => t.id === tabId);
        if (idx < 0) return g;
        const tabs = g.tabs.filter((t) => t.id !== tabId);
        let activeTabId = g.activeTabId;
        if (g.activeTabId === tabId) {
          // Fall back to the neighbour at the same index, else the last tab.
          const next = tabs[Math.min(idx, tabs.length - 1)];
          activeTabId = next?.id ?? null;
        }
        return { ...g, tabs, activeTabId };
      });
      return { groups: pruneEmptyGroups(groups) };
    });
  },

  closeOtherTabs: (groupId, tabId) => {
    set((state) => ({
      groups: state.groups.map((g) =>
        g.id !== groupId
          ? g
          : {
              ...g,
              tabs: g.tabs.filter((t) => t.id === tabId),
              activeTabId: tabId,
            },
      ),
    }));
  },

  setActiveTab: (groupId, tabId) => {
    set((state) => ({
      groups: state.groups.map((g) =>
        g.id === groupId ? { ...g, activeTabId: tabId } : g,
      ),
    }));
  },

  setTabDirty: (tabId, dirty) => {
    set((state) => ({
      groups: state.groups.map((g) => ({
        ...g,
        // An edit promotes the tab: a preview never stays ephemeral once it
        // carries unsaved work.
        tabs: g.tabs.map((t) =>
          t.id === tabId
            ? dirty
              ? { ...t, dirty: true, preview: false }
              : { ...t, dirty }
            : t,
        ),
      })),
    }));
  },

  setTabTitle: (tabId, title) => {
    set((state) => ({
      groups: state.groups.map((g) => ({
        ...g,
        tabs: g.tabs.map((t) => (t.id === tabId ? { ...t, title } : t)),
      })),
    }));
  },

  splitRight: (groupId, tabId) => {
    set((state) => {
      const source = state.groups.find((g) => g.id === groupId);
      if (source == null) return state;
      const tab = source.tabs.find((t) => t.id === tabId);
      if (tab == null) return state;

      let groups = state.groups;
      // Move when the source keeps at least one tab behind; copy when this
      // tab is all it had (the spec's "moves/copies").
      const moving = source.tabs.length > 1;
      if (moving) {
        groups = groups.map((g) =>
          g.id !== groupId
            ? g
            : {
                ...g,
                tabs: g.tabs.filter((t) => t.id !== tabId),
                activeTabId:
                  g.activeTabId === tabId
                    ? (g.tabs.filter((t) => t.id !== tabId)[0]?.id ?? null)
                    : g.activeTabId,
              },
        );
      }

      const second = groups.find((g) => g.id !== groupId);
      const targetId = second?.id ?? "g2";
      const copy: TabItem = moving ? tab : { ...tab, id: nextTabId() };
      groups = groups.map((g) => {
        if (g.id !== targetId) return g;
        const tabs = g.tabs.some((t) => t.id === copy.id)
          ? g.tabs
          : [...g.tabs, copy];
        return { ...g, tabs, activeTabId: copy.id };
      });
      if (!groups.some((g) => g.id === targetId)) {
        groups = [
          ...groups,
          { id: targetId, tabs: [copy], activeTabId: copy.id },
        ];
      }
      return { groups: pruneEmptyGroups(groups) };
    });
  },
}));

// Persist on every change (the layout store does the same for its slice).
useTabsStore.subscribe((state) => {
  try {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ groups: state.groups }),
    );
  } catch {
    // Storage blocked: tabs still work for this session.
  }
});

// Find the tab id for a document identity, or null when it is not open.
// Viewers use this to sync their dirty/title state back into the tab.
export function tabIdFor(
  kind: DocKind,
  workspaceId: string,
  ref: string,
): string | null {
  const identity = tabIdentity({ kind, workspaceId, ref });
  for (const group of useTabsStore.getState().groups) {
    for (const tab of group.tabs) {
      if (tabIdentity(tab) === identity) return tab.id;
    }
  }
  return null;
}

// Test/teardown helper: reset to one empty group (used by tests only).
export function resetTabsStore(): void {
  useTabsStore.setState({
    groups: [{ id: "g1", tabs: [], activeTabId: null }],
  });
}
