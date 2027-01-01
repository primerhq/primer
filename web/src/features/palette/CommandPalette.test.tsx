import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CommandPalette } from "./CommandPalette";
import { useGlobalShortcuts } from "@/features/shell/useGlobalShortcuts";
import { useDialogStore, usePaletteStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

import { apiGet, apiPost } from "@/api/client";

// Where the address ends up, read from inside the router.
function LocationProbe() {
  const { pathname, search } = useLocation();
  return <span data-testid="address">{`${pathname}${search}`}</span>;
}

// A harness that registers the global shortcuts and mounts the palette,
// mirroring how the shell wires them.
function Harness() {
  useGlobalShortcuts(true);
  return <CommandPalette />;
}

function renderPalette(initialEntry = "/") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <LocationProbe />
        <Harness />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(apiGet).mockImplementation(async () => ({ items: [], total: 0 }));
  vi.mocked(apiPost).mockResolvedValue({ items: [], total: 0 });
  usePaletteStore.setState({ open: false });
  useDialogStore.setState({
    sessionDialogOpen: false,
    workspaceDialogOpen: false,
  });
  usePreferences.setState({ activeWorkspaceId: null });
});

describe("CommandPalette", () => {
  it("opens on Ctrl+K and stays shut while a terminal is focused", async () => {
    renderPalette();

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(
      await screen.findByRole("dialog", { name: "Command palette" }),
    ).toBeInTheDocument();

    // Close it, then focus inside .xterm: the guard must hold.
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(usePaletteStore.getState().open).toBe(false));

    const terminal = document.createElement("div");
    terminal.className = "xterm";
    const input = document.createElement("input");
    terminal.append(input);
    document.body.append(terminal);
    input.focus();
    expect(document.activeElement).toBe(input);

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    await waitFor(() => expect(usePaletteStore.getState().open).toBe(false));
    terminal.remove();
  });

  it("moves with ArrowDown and runs the selected action on Enter", async () => {
    renderPalette();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    await screen.findByRole("dialog", { name: "Command palette" });
    const input = screen.getByLabelText("Search");
    input.focus();

    // First action is "New session"; ArrowDown moves to "New workspace".
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() =>
      expect(useDialogStore.getState().workspaceDialogOpen).toBe(true),
    );
    // The palette closed after running the action.
    expect(usePaletteStore.getState().open).toBe(false);
  });

  it("shows the subscriptions tab from its command", async () => {
    usePreferences.setState({
      rightPanelTab: "files",
      rightPanelOpen: false,
      focusMode: false,
    });
    renderPalette();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    await userEvent.click(
      await screen.findByRole("option", { name: "Show subscriptions" }),
    );
    expect(usePreferences.getState()).toMatchObject({
      rightPanelTab: "subscriptions",
      rightPanelOpen: true,
    });
  });

  it("finds commands and wiki pages by what is typed", async () => {
    vi.mocked(apiGet).mockImplementation(async (path: string) =>
      path.startsWith("/collections/system/documents")
        ? {
            documents: [
              { path: "workspaces/stored-files" },
              { path: "triggers/overview" },
            ],
            next_after_path: null,
          }
        : { items: [], total: 0 },
    );
    renderPalette();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    await userEvent.type(await screen.findByLabelText("Search"), "stored");

    expect(
      await screen.findByRole("option", { name: /workspaces\/stored-files/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Show stored files" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /triggers/ })).toBeNull();
  });

  it("offers the browser action on a session path and not on another page", async () => {
    // A session path: the action is there.
    renderPalette("/studio/w/ws-1/s/sess-1");
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    await userEvent.type(await screen.findByLabelText("Search"), "browser");
    const option = await screen.findByRole("option", { name: "Open browser" });
    await userEvent.click(option);
    await waitFor(() =>
      expect(screen.getByTestId("address")).toHaveTextContent(
        "/studio/w/ws-1/s/sess-1?browser=sess-1",
      ),
    );
  });

  it("does not offer the browser action off a session path", async () => {
    renderPalette("/platform");
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    await userEvent.type(await screen.findByLabelText("Search"), "browser");
    expect(screen.queryByRole("option", { name: "Open browser" })).toBeNull();
  });

  it("closes cleanly on Escape", async () => {
    renderPalette();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Search");

    await userEvent.clear(input);
    await userEvent.type(input, "{Escape}");

    await waitFor(() => expect(usePaletteStore.getState().open).toBe(false));
  });

  it("exposes combobox/listbox/option semantics and no internal jargon", async () => {
    renderPalette();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    await screen.findByRole("dialog", { name: "Command palette" });

    expect(screen.getByRole("combobox")).toBeInTheDocument();
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    expect(screen.getAllByRole("option").length).toBeGreaterThan(0);
    expect(
      screen.getByRole("option", { name: /New session/i }),
    ).toHaveAttribute("aria-selected", "true");

    const text = document.body.textContent ?? "";
    expect(text).not.toContain("parked on you");
    expect(text).not.toContain("frecency-ranked");
    expect(text).not.toContain("one verb registry");
    expect(text).not.toContain("ask_user");
  });
});
