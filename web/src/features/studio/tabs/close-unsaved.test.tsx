import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { TooltipProvider } from "@/components/ui";
import { fileKey, useDrafts } from "../drafts";
import { TabGroupsHost } from "./TabGroupsHost";
import { resetTabsStore, useTabsStore } from "./tabs-store";

vi.mock("../viewers/FileViewer", () => ({ FileViewer: () => <div /> }));
vi.mock("../session/SessionView", () => ({ SessionView: () => <div /> }));

function open(ref: string): void {
  useTabsStore
    .getState()
    .openTab(
      { id: ref, kind: "file", workspaceId: "ws-1", ref, title: ref },
      { promote: true },
    );
}

function edit(ref: string): void {
  useDrafts
    .getState()
    .putFile(fileKey("ws-1", ref), { text: "new", saved: "old", etag: null });
}

const openTitles = () =>
  useTabsStore.getState().groups[0]?.tabs.map((t) => t.title);

function renderHost(): void {
  render(
    <TooltipProvider>
      <MemoryRouter initialEntries={["/studio/w/ws-1"]}>
        <Routes>
          <Route path="/studio/w/:wid/*" element={<TabGroupsHost />} />
        </Routes>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

async function closeOthersFrom(name: RegExp): Promise<void> {
  fireEvent.contextMenu(screen.getByRole("tab", { name }));
  await userEvent.click(
    await screen.findByRole("menuitem", { name: "Close others" }),
  );
}

beforeEach(() => {
  resetTabsStore();
  useDrafts.setState({ owner: null, files: {}, messages: {} });
  open("a.txt");
  open("b.txt");
  open("c.txt");
});

describe("closing tabs with unsaved edits", () => {
  it("asks first, and keeps the tab and the edits on Cancel", async () => {
    edit("a.txt");
    renderHost();
    await userEvent.click(screen.getByRole("button", { name: "Close a.txt" }));
    expect(
      screen.getByText("Discard your changes to a.txt?"),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(openTitles()).toEqual(["a.txt", "b.txt", "c.txt"]);
    expect(useDrafts.getState().files).toHaveProperty("ws-1:a.txt");
  });

  it("closes and drops the edits once confirmed", async () => {
    edit("a.txt");
    renderHost();
    await userEvent.click(screen.getByRole("button", { name: "Close a.txt" }));
    await userEvent.click(
      screen.getByRole("button", { name: "Discard changes" }),
    );
    expect(openTitles()).toEqual(["b.txt", "c.txt"]);
    expect(useDrafts.getState().files).toEqual({});
  });

  it("closes a clean tab without a question", async () => {
    renderHost();
    await userEvent.click(screen.getByRole("button", { name: "Close b.txt" }));
    expect(openTitles()).toEqual(["a.txt", "c.txt"]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("asks once for all the tabs Close others would take", async () => {
    edit("a.txt");
    edit("c.txt");
    renderHost();
    await closeOthersFrom(/b\.txt/);
    expect(
      screen.getByText("Discard your changes to 2 files?"),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Discard changes" }),
    );
    expect(openTitles()).toEqual(["b.txt"]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("does not ask when another pane still shows the file", async () => {
    useTabsStore.getState().closeOtherTabs("g1", "a.txt");
    useTabsStore.getState().splitRight("g1", "a.txt");
    edit("a.txt");
    renderHost();
    await userEvent.click(
      screen.getAllByRole("button", { name: "Close a.txt" })[1] as HTMLElement,
    );
    expect(useTabsStore.getState().groups).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(useDrafts.getState().files).toHaveProperty("ws-1:a.txt");
  });
});
