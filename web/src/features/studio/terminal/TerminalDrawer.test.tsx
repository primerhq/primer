import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { usePaletteStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import { useGlobalShortcuts } from "@/features/shell/useGlobalShortcuts";
import { apiGet } from "@/api/client";
import { TerminalDrawer } from "./TerminalDrawer";

// ---- the xterm + WebSocket mocks (hoisted: vi.mock factories run before
// module evaluation, so the classes live in vi.hoisted) --------------------------

const mocks = vi.hoisted(() => {
  class MockTerminal {
    cols = 80;
    rows = 24;
    written: string[] = [];
    onDataCb: ((data: string) => void) | null = null;
    onResizeCb: ((size: { cols: number; rows: number }) => void) | null = null;
    openCalled = false;
    disposed = false;
    open(): void {
      this.openCalled = true;
    }
    loadAddon(): void {
      // The fit addon needs no bookkeeping in the mock.
    }
    write(data: Uint8Array): void {
      this.written.push(new TextDecoder().decode(data));
    }
    writeln(text: string): void {
      this.written.push(text);
    }
    onData(cb: (data: string) => void): { dispose: () => void } {
      this.onDataCb = cb;
      return { dispose: () => undefined };
    }
    onResize(cb: (size: { cols: number; rows: number }) => void): {
      dispose: () => void;
    } {
      this.onResizeCb = cb;
      return { dispose: () => undefined };
    }
    clear(): void {
      this.written = [];
    }
    dispose(): void {
      this.disposed = true;
    }
  }

  class MockFitAddon {
    fit(): void {
      // No-op in the test environment.
    }
  }

  const wsInstances: MockWebSocket[] = [];

  class MockWebSocket {
    static OPEN = 1;
    url: string;
    binaryType = "";
    readyState = 0;
    sent: unknown[] = [];
    onopen: ((ev: unknown) => void) | null = null;
    onmessage: ((ev: unknown) => void) | null = null;
    onclose: ((ev: unknown) => void) | null = null;
    constructor(url: string) {
      this.url = url;
      wsInstances.push(this);
    }
    send(data: unknown): void {
      this.sent.push(data);
    }
    close(): void {
      this.readyState = 3;
    }
  }

  return { MockTerminal, MockFitAddon, MockWebSocket, wsInstances };
});

vi.mock("@xterm/xterm", () => ({ Terminal: mocks.MockTerminal }));
vi.mock("@xterm/addon-fit", () => ({ FitAddon: mocks.MockFitAddon }));
vi.stubGlobal("WebSocket", mocks.MockWebSocket);
const wsInstances = mocks.wsInstances;

// ---- the harness ------------------------------------------------------------------

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

function Harness(): null {
  useGlobalShortcuts(true);
  return null;
}

function renderDrawer() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Harness />
        <TerminalDrawer workspaceId="ws-1" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedGet.mockResolvedValue({ items: [] });
  wsInstances.length = 0;
  usePaletteStore.getState().setOpen(false);
});

describe("TerminalDrawer", () => {
  it("marks its root data-terminal-root for the shortcut guard", () => {
    renderDrawer();
    const drawer = screen.getByTestId("terminal-drawer");
    expect(drawer).toHaveAttribute("data-terminal-root", "true");
  });

  it("connects the PTY socket with cols and rows", () => {
    renderDrawer();
    expect(wsInstances).toHaveLength(1);
    expect(wsInstances[0]?.url).toContain(
      "/v1/workspaces/ws-1/terminal?cols=80&rows=24",
    );
  });

  it("Ctrl+K inside the terminal never hijacks the palette", async () => {
    renderDrawer();
    // Focus a control INSIDE the terminal root and fire Ctrl+K.
    const closeBtn = screen.getByLabelText("Close terminal");
    closeBtn.focus();
    expect(document.activeElement).toBe(closeBtn);
    await userEvent.keyboard("{Control>}k{/Control}");
    expect(usePaletteStore.getState().open).toBe(false);
  });

  it("Ctrl+K OUTSIDE the terminal still opens the palette (control)", async () => {
    renderDrawer();
    (document.activeElement as HTMLElement | null)?.blur();
    await userEvent.keyboard("{Control>}k{/Control}");
    expect(usePaletteStore.getState().open).toBe(true);
  });

  it("renders a clean Reconnect button when the socket closes", async () => {
    renderDrawer();
    expect(screen.getByTestId("terminal-status")).toHaveTextContent(
      "Connecting",
    );
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    sock.readyState = 1;
    sock.onclose?.({ code: 1006, reason: "" });
    await waitFor(() =>
      expect(screen.getByTestId("terminal-reconnect")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("terminal-reconnect")).toHaveTextContent(
      "Reconnect",
    );
    expect(screen.getByTestId("terminal-status")).toHaveTextContent(
      "Disconnected",
    );
    // The close reason reads as a transient loss, not a permanent denial.
    expect(screen.getByTestId("terminal-denied")).toHaveTextContent(
      "Connection lost",
    );
  });

  it.each([
    ["", "disabled for this workspace"],
    ["forbidden_origin", "not the one primer knows itself by"],
  ])("a 4403 close with reason '%s' says why", async (reason, words) => {
    renderDrawer();
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    sock.onclose?.({ code: 4403, reason });
    await waitFor(() =>
      expect(screen.getByTestId("terminal-denied")).toHaveTextContent(words),
    );
  });

  it("says a workspace has no terminal and does not offer to try again", async () => {
    renderDrawer();
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    sock.onclose?.({ code: 1011, reason: "terminal_unsupported" });
    await waitFor(() =>
      expect(screen.getByTestId("terminal-denied")).toHaveTextContent(
        "This workspace has no terminal.",
      ),
    );
    expect(screen.queryByTestId("terminal-reconnect")).not.toBeInTheDocument();
    expect(wsInstances).toHaveLength(1);
  });

  it("a terminal that failed to open can be tried again", async () => {
    renderDrawer();
    const sock = wsInstances[0];
    if (sock == null) throw new Error("no socket");
    sock.onclose?.({ code: 1011, reason: "terminal_open_failed" });
    await waitFor(() =>
      expect(screen.getByTestId("terminal-reconnect")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("terminal-denied")).toHaveTextContent(
      "Connection lost",
    );
  });

  it("Close terminal sets the preference shut", async () => {
    usePreferences.getState().setTerminalOpen(true);
    renderDrawer();
    await userEvent.click(screen.getByLabelText("Close terminal"));
    await waitFor(() =>
      expect(usePreferences.getState().terminalOpen).toBe(false),
    );
  });
});
