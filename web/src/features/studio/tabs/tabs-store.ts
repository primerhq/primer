// The document tab store: at most TWO side-by-side groups (a full-width
// group, or a split pair). Tabs are identified by (kind, workspaceId, ref):
// opening the same identity twice activates the existing tab instead of
// creating a duplicate. Promoted tabs persist; a preview open replaces the
// group's other preview tab (the single-click-follows-you behavior), and a
// promoted open never evicts. Persisted under `primer.next.tabs` so a reload
// restores the open documents.
import { create } from "zustand";

const DOC_KINDS = [
  "session",
  "multiplex",
  "file",
  "diff",
  "wiki",
  "audit",
  "graph",
] as const;
export type DocKind = (typeof DOC_KINDS)[number];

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

// Keep focusedGroupId pointed at a group that still exists; fall back to the
// first group when it does not (a split that closed, or a reset).
function clampFocused(
  focused: string | null,
  groups: TabGroup[],
): string | null {
  if (groups.length <= 1) return null;
  if (focused != null && groups.some((g) => g.id === focused)) return focused;
  return groups[0]?.id ?? null;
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
      // A tab of a kind this release does not know (an older one had more) is dropped.
      const tabs = g.tabs
        .filter(
          (t) =>
            typeof t?.id === "string" &&
            DOC_KINDS.includes(t?.kind) &&
            typeof t?.workspaceId === "string" &&
            typeof t?.ref === "string",
        )
        // An unsaved buffer does not survive a reload, so nor does its mark.
        .map((t) => ({ ...t, dirty: undefined }));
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
  /** The group whose tab bar carries the split/focus highlight, or null
   *  when the layout is a single full-width group. */
  focusedGroupId: string | null;

  openTab: (tab: TabItem, opts?: OpenTabOptions) => void;
  promoteTab: (groupId: string, tabId: string) => void;
  closeTab: (groupId: string, tabId: string) => void;
  closeOtherTabs: (groupId: string, tabId: string) => void;
  setActiveTab: (groupId: string, tabId: string) => void;
  setTabDirty: (tabId: string, dirty: boolean) => void;
  setTabTitle: (tabId: string, title: string) => void;
  splitRight: (groupId: string, tabId: string) => void;
  focusGroup: (groupId: string) => void;
  closeSplit: () => void;
}

export const useTabsStore = create<TabsState>((set) => ({
  groups: initialGroups(),
  focusedGroupId: null,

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
        groups = pruneEmptyGroups(groups);
        return {
          groups,
          focusedGroupId: clampFocused(targetGroupId, groups),
        };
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
          focusedGroupId: null,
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
      const pruned = pruneEmptyGroups(groups);
      return {
        groups: pruned,
        focusedGroupId: clampFocused(targetGroupId, pruned),
      };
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
      const pruned = pruneEmptyGroups(groups);
      return {
        groups: pruned,
        focusedGroupId: clampFocused(state.focusedGroupId, pruned),
      };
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
    set((state) => {
      const groups = state.groups.map((g) =>
        g.id === groupId ? { ...g, activeTabId: tabId } : g,
      );
      return {
        groups,
        focusedGroupId:
          state.groups.length > 1 ? groupId : clampFocused(null, groups),
      };
    });
  },

  // Marks every tab of the document: a split can show one file twice.
  setTabDirty: (tabId, dirty) => {
    set((state) => {
      const marked = state.groups
        .flatMap((g) => g.tabs)
        .find((t) => t.id === tabId);
      if (marked == null) return state;
      return {
        groups: state.groups.map((g) => ({
          ...g,
          // An edit promotes the tab: a preview never stays ephemeral once it
          // carries unsaved work.
          tabs: g.tabs.map((t) =>
            sameIdentity(t, marked)
              ? dirty
                ? { ...t, dirty: true, preview: false }
                : { ...t, dirty }
              : t,
          ),
        })),
      };
    });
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
      groups = pruneEmptyGroups(groups);
      // The freshly split group becomes the focused one: the split is an
      // explicit act on it, and its tab bar shows the focus highlight.
      return { groups, focusedGroupId: targetId };
    });
  },

  focusGroup: (groupId) => {
    set((state) => ({
      focusedGroupId: state.groups.some((g) => g.id === groupId)
        ? groupId
        : clampFocused(state.focusedGroupId, state.groups),
    }));
  },

  // Merge the second group back into the first: tabs from groups[1] join
  // groups[0] without duplicates (identity-checked), groups[0].activeTabId
  // stays intact, and the second group drops.
  closeSplit: () => {
    set((state) => {
      if (state.groups.length < 2) {
        return { groups: state.groups, focusedGroupId: null };
      }
      const [first, second] = state.groups;
      if (first == null || second == null) {
        return { groups: state.groups, focusedGroupId: null };
      }
      const merged = [
        {
          ...first,
          tabs: [
            ...first.tabs,
            ...second.tabs.filter(
              (t) => !first.tabs.some((o) => sameIdentity(o, t)),
            ),
          ],
        },
      ];
      return { groups: merged, focusedGroupId: null };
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
    focusedGroupId: null,
  });
}
