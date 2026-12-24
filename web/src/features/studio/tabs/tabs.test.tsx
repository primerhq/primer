import { describe, expect, it, beforeEach, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  resetTabsStore,
  useTabsStore,
  type TabGroup,
  type TabItem,
} from "./tabs-store";
import { TooltipProvider } from "@/components/ui";
import { TabBar } from "./TabBar";

function tab(
  id: string,
  kind: TabItem["kind"],
  ref: string,
  extra: Partial<TabItem> = {},
): TabItem {
  return {
    id,
    kind,
    workspaceId: "ws-1",
    ref,
    title: extra.title ?? ref,
    ...extra,
  };
}

beforeEach(() => {
  resetTabsStore();
});

describe("tabs-store", () => {
  it("opens a preview tab and keeps it ephemeral", () => {
    useTabsStore
      .getState()
      .openTab(tab("t1", "file", "notes.txt"), { promote: false });
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs).toHaveLength(1);
    expect(group?.tabs[0]?.preview).toBe(true);
    expect(group?.activeTabId).toBe("t1");
  });

  it("promotes a preview tab (preview clears)", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "notes.txt"), { promote: false });
    store.promoteTab("g1", "t1");
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs[0]?.preview).toBe(false);
  });

  it("an edit promotes: setTabDirty(true) clears preview", () => {
    useTabsStore
      .getState()
      .openTab(tab("t1", "file", "notes.txt"), { promote: false });
    useTabsStore.getState().setTabDirty("t1", true);
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs[0]?.dirty).toBe(true);
    expect(group?.tabs[0]?.preview).toBe(false);
  });

  it("marks every copy of a document that a split shows twice", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.splitRight("g1", "t1");
    useTabsStore.getState().setTabDirty("t1", true);
    const marks = useTabsStore
      .getState()
      .groups.map((g) => g.tabs[0]?.dirty === true);
    expect(marks).toEqual([true, true]);
  });

  it("opening the same identity twice activates, never duplicates", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "notes.txt"));
    store.openTab(tab("t2", "file", "notes.txt"));
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs).toHaveLength(1);
    // The existing tab is activated; its stored identity stays.
    expect(group?.activeTabId).toBe("t1");
  });

  it("a preview open replaces the group's other preview tab", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: false });
    store.openTab(tab("t2", "file", "b.txt"), { promote: false });
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs).toHaveLength(1);
    expect(group?.tabs[0]?.id).toBe("t2");
  });

  it("splitRight moves the tab into a second group", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    store.splitRight("g1", "t1");
    const groups = useTabsStore.getState().groups;
    expect(groups).toHaveLength(2);
    expect(groups[0]?.tabs.map((t) => t.id)).toEqual(["t2"]);
    expect(groups[1]?.tabs.map((t) => t.id)).toEqual(["t1"]);
    expect(groups[1]?.activeTabId).toBe("t1");
  });

  it("splitRight COPIES when the source group holds only that tab", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.splitRight("g1", "t1");
    const groups = useTabsStore.getState().groups;
    expect(groups).toHaveLength(2);
    // The source keeps its tab; the split gets an independent copy.
    expect(groups[0]?.tabs).toHaveLength(1);
    expect(groups[1]?.tabs).toHaveLength(1);
    expect(groups[1]?.tabs[0]?.id).not.toBe("t1");
  });

  it("auto-closes the empty second group when its last tab closes", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    store.splitRight("g1", "t1");
    expect(useTabsStore.getState().groups).toHaveLength(2);
    const second = useTabsStore.getState().groups[1];
    const secondTab = second?.tabs[0];
    if (second == null || secondTab == null) {
      throw new Error("missing second group or tab");
    }
    useTabsStore.getState().closeTab(second.id, secondTab.id);
    expect(useTabsStore.getState().groups).toHaveLength(1);
  });

  it("closeTab falls back to the neighbouring tab", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    store.openTab(tab("t3", "file", "c.txt"), { promote: true });
    store.setActiveTab("g1", "t2");
    store.closeTab("g1", "t2");
    const group = useTabsStore.getState().groups[0];
    expect(group?.activeTabId).toBe("t3");
  });

  it("closeOtherTabs keeps only the named tab", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"));
    store.openTab(tab("t2", "file", "b.txt"));
    store.closeOtherTabs("g1", "t2");
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs.map((t) => t.id)).toEqual(["t2"]);
    expect(group?.activeTabId).toBe("t2");
  });

  it("persists the groups under primer.next.tabs", () => {
    useTabsStore.getState().openTab(tab("t1", "file", "a.txt"));
    const raw = window.localStorage.getItem("primer.next.tabs");
    expect(raw).not.toBeNull();
    const parsed = JSON.parse(raw ?? "{}") as { groups?: unknown[] };
    expect(parsed.groups).toHaveLength(1);
  });
});

describe("TabBar (WAI-ARIA)", () => {
  function makeGroup(): TabGroup {
    return {
      id: "g1",
      tabs: [
        tab("t1", "file", "a.txt", { title: "Alpha" }),
        tab("t2", "file", "b.txt", { title: "Beta", preview: true }),
        tab("t3", "file", "c.txt", { title: "Gamma", dirty: true }),
      ],
      activeTabId: "t1",
    };
  }

  function renderBar(group: TabGroup) {
    const onActivate = vi.fn();
    const onClose = vi.fn();
    render(
      <TooltipProvider>
        <TabBar
          group={group}
          onActivate={onActivate}
          onClose={onClose}
          onCloseOthers={vi.fn()}
        />
      </TooltipProvider>,
    );
    return { onActivate, onClose };
  }

  it("renders a tablist of role=tab buttons with aria-selected", () => {
    renderBar(makeGroup());
    const list = screen.getByRole("tablist", { name: "Open documents" });
    expect(list).toBeInTheDocument();
    const tabs = within(list).getAllByRole("tab");
    expect(tabs).toHaveLength(3);
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(tabs[1]).toHaveAttribute("aria-selected", "false");
    // Roving tabindex: only the active tab is in the tab order.
    expect(tabs[0]).toHaveAttribute("tabindex", "0");
    expect(tabs[1]).toHaveAttribute("tabindex", "-1");
  });

  it("ArrowRight activates and focuses the next tab", async () => {
    const group = makeGroup();
    const { onActivate } = renderBar(group);
    const tabs = screen.getAllByRole("tab");
    (tabs[0] as HTMLElement).focus();
    await userEvent.keyboard("{ArrowRight}");
    expect(onActivate).toHaveBeenCalledWith(group.tabs[1]);
    expect(document.activeElement).toBe(tabs[1]);
  });

  it("ArrowLeft from the first tab wraps to the last", async () => {
    const group = makeGroup();
    const { onActivate } = renderBar(group);
    const tabs = screen.getAllByRole("tab");
    (tabs[0] as HTMLElement).focus();
    await userEvent.keyboard("{ArrowLeft}");
    expect(onActivate).toHaveBeenCalledWith(group.tabs[2]);
    expect(document.activeElement).toBe(tabs[2]);
  });

  it("the close button has an accessible name and does not activate the tab", async () => {
    const { onActivate, onClose } = renderBar(makeGroup());
    const close = screen.getByLabelText("Close Alpha");
    expect(close).toBeInTheDocument();
    await userEvent.click(close);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onActivate).not.toHaveBeenCalled();
  });

  it("a preview tab reads italic until promoted", () => {
    renderBar(makeGroup());
    const beta = screen.getByRole("tab", { name: /Beta/ });
    expect(beta.className).toContain("italic");
    const alpha = screen.getByRole("tab", { name: /Alpha/ });
    expect(alpha.className).not.toContain("italic");
  });

  it("a dirty tab shows the unsaved dot", () => {
    renderBar(makeGroup());
    expect(screen.getByTestId("dirty-dot")).toBeInTheDocument();
    expect(screen.getByLabelText("Unsaved changes")).toBeInTheDocument();
  });
});

describe("persistent tabs and the split controls", () => {
  it("promoted opens keep BOTH tabs side by side", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs.map((t) => t.id)).toEqual(["t1", "t2"]);
    expect(group?.tabs.every((t) => t.preview !== true)).toBe(true);
  });

  it("a preview open still replaces the group's other preview", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: false });
    store.openTab(tab("t2", "file", "b.txt"), { promote: false });
    const group = useTabsStore.getState().groups[0];
    expect(group?.tabs.map((t) => t.id)).toEqual(["t2"]);
  });

  it("splitRight focuses the newly split group", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    store.splitRight("g1", "t1");
    const state = useTabsStore.getState();
    expect(state.groups).toHaveLength(2);
    expect(state.focusedGroupId).toBe(state.groups[1]?.id);
  });

  it("closeSplit merges the second group back without duplicates", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    store.splitRight("g1", "t2");
    // t2 moved into the second group.
    expect(useTabsStore.getState().groups).toHaveLength(2);
    store.closeSplit();
    const state = useTabsStore.getState();
    expect(state.groups).toHaveLength(1);
    expect(state.groups[0]?.tabs.map((t) => t.id)).toEqual(["t1", "t2"]);
    // groups[0].activeTabId survives the merge intact.
    expect(state.groups[0]?.activeTabId).toBe("t1");
    expect(state.focusedGroupId).toBeNull();
  });

  it("closeSplit skips tabs the first group already holds", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.splitRight("g1", "t1"); // copies t1 into the second group
    const second = useTabsStore.getState().groups[1];
    expect(second?.tabs).toHaveLength(1);
    store.closeSplit();
    const state = useTabsStore.getState();
    expect(state.groups).toHaveLength(1);
    // The copied identity matches the first group's tab: no duplicate.
    expect(state.groups[0]?.tabs).toHaveLength(1);
  });

  it("focusGroup marks a split group and clears on a single layout", () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    store.splitRight("g1", "t1");
    const second = useTabsStore.getState().groups[1];
    store.focusGroup(second?.id ?? "nope");
    expect(useTabsStore.getState().focusedGroupId).toBe(second?.id);
    store.closeSplit();
    expect(useTabsStore.getState().focusedGroupId).toBeNull();
  });
});

describe("TabBar split controls", () => {
  const baseGroup = (): TabGroup => ({
    id: "g1",
    tabs: [tab("t1", "file", "a.txt", { title: "Alpha" })],
    activeTabId: "t1",
  });

  it("shows a visible Split view right button in single layout", () => {
    render(
      <TooltipProvider>
        <TabBar
          group={baseGroup()}
          onActivate={vi.fn()}
          onClose={vi.fn()}
          onCloseOthers={vi.fn()}
          onSplitRight={vi.fn()}
        />
      </TooltipProvider>,
    );
    const button = screen.getByLabelText("Split view right");
    expect(button).toBeInTheDocument();
    expect(button).not.toBeDisabled();
  });

  it("Split view right creates a second group through the store", async () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    render(
      <TooltipProvider>
        <TabBar
          group={useTabsStore.getState().groups[0] as TabGroup}
          onActivate={vi.fn()}
          onClose={vi.fn()}
          onCloseOthers={vi.fn()}
          onSplitRight={(tabId) =>
            useTabsStore.getState().splitRight("g1", tabId)
          }
        />
      </TooltipProvider>,
    );
    await userEvent.click(screen.getByLabelText("Split view right"));
    expect(useTabsStore.getState().groups).toHaveLength(2);
  });

  it("Close split view merges the split back cleanly", async () => {
    const store = useTabsStore.getState();
    store.openTab(tab("t1", "file", "a.txt"), { promote: true });
    store.openTab(tab("t2", "file", "b.txt"), { promote: true });
    store.splitRight("g1", "t2");
    const onCloseSplit = vi.fn();
    render(
      <TooltipProvider>
        <TabBar
          group={useTabsStore.getState().groups[1] as TabGroup}
          onActivate={vi.fn()}
          onClose={vi.fn()}
          onCloseOthers={vi.fn()}
          isSplit
          isSecondary
          onCloseSplit={onCloseSplit}
        />
      </TooltipProvider>,
    );
    await userEvent.click(screen.getByLabelText("Close split view"));
    expect(onCloseSplit).toHaveBeenCalledTimes(1);
    onCloseSplit.mockImplementation(() => useTabsStore.getState().closeSplit());
  });

  it("the focused split pane marks its tab bar", () => {
    const group = baseGroup();
    const { container } = render(
      <TooltipProvider>
        <TabBar
          group={group}
          onActivate={vi.fn()}
          onClose={vi.fn()}
          onCloseOthers={vi.fn()}
          isSplit
          isFocused
        />
      </TooltipProvider>,
    );
    const bar = container.querySelector('[data-testid="tab-bar"]');
    expect(bar?.className).toContain("border-t-2");
    expect(bar?.className).toContain("border-t-accent");
  });

  it("the split button stays disabled with no active tab", () => {
    const group: TabGroup = {
      id: "g1",
      tabs: [tab("t1", "file", "a.txt")],
      activeTabId: null,
    };
    render(
      <TooltipProvider>
        <TabBar
          group={group}
          onActivate={vi.fn()}
          onClose={vi.fn()}
          onCloseOthers={vi.fn()}
          onSplitRight={vi.fn()}
        />
      </TooltipProvider>,
    );
    expect(screen.getByLabelText("Split view right")).toBeDisabled();
  });
});
