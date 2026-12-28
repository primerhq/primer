import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MobileBottomNav } from "./MobileBottomNav";
import { TooltipProvider } from "@/components/ui";
import { apiGet } from "@/api/client";
import { usePreferences } from "@/stores/preferences";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

beforeEach(() => {
  mockedGet.mockReset();
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/auth/status") {
      return {
        has_user: true,
        authenticated: true,
        role: "admin",
        username: "op",
        principal: { type: "user", id: "u-1", display: "op" },
        must_change_password: false,
        setup_complete: true,
        setup_missing: [],
      };
    }
    if (path === "/yields/pending") {
      return {
        items: [
          {
            workspace_id: "ws-1",
            workspace_name: "Alpha",
            session_id: "sess-1",
            session_name: "Smoke session",
            kind: "approval",
          },
        ],
        total: 1,
      };
    }
    if (path.startsWith("/workspaces")) {
      return {
        items: [
          {
            id: "ws-1",
            name: "Alpha",
            access: { owners: ["u-1"], grants: {} },
          },
        ],
        total: 1,
      };
    }
    return {};
  });
});

function renderNav() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <MemoryRouter initialEntries={["/studio"]}>
          <MobileBottomNav />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

describe("MobileBottomNav", () => {
  it("renders the four thumb-zone tabs with accessible names", async () => {
    renderNav();
    // The badge rides the Inbox tab's accessible name once yields load.
    expect(
      await screen.findByRole("button", { name: "Inbox 1 pending" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Spaces" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Files" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More" })).toBeInTheDocument();
  });

  it("opens the More sheet and dismisses it with Escape", async () => {
    const user = userEvent.setup();
    renderNav();
    await user.click(await screen.findByRole("button", { name: "More" }));
    const dialog = await screen.findByRole("dialog", { name: "More" });
    expect(dialog).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Platform" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Command palette" }),
    ).toBeInTheDocument();
    // The theme switcher rides in the sheet: its fieldset carries the
    // Light | Dark | System choices (the "System" option shares its name
    // with the System row, so assert it through the group).
    const themeGroup = screen.getByRole("group", { name: "Theme" });
    expect(
      within(themeGroup).getByRole("button", { name: "System" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Log out/ }),
    ).toBeInTheDocument();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "More" })).toBeNull();
  });

  it("dismisses the More sheet with the Close button", async () => {
    const user = userEvent.setup();
    renderNav();
    await user.click(await screen.findByRole("button", { name: "More" }));
    await screen.findByRole("dialog", { name: "More" });
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog", { name: "More" })).toBeNull();
  });

  it("lists pending items in the Inbox sheet", async () => {
    const user = userEvent.setup();
    renderNav();
    await user.click(
      await screen.findByRole("button", { name: "Inbox 1 pending" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Inbox" });
    expect(dialog).toBeInTheDocument();
    expect(screen.getByText("Smoke session")).toBeInTheDocument();
    expect(screen.getByText("Approval")).toBeInTheDocument();
  });

  it("has the Subscriptions tab in the sheet with Files and Audit", async () => {
    const user = userEvent.setup();
    usePreferences.setState({ rightPanelTab: "subscriptions" });
    renderNav();
    await user.click(await screen.findByRole("button", { name: "Files" }));
    expect(
      await screen.findByRole("tab", { name: "Subscriptions" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Audit" })).toBeInTheDocument();
    expect(
      screen.getByText("Open a session to see what it is subscribed to."),
    ).toBeInTheDocument();
  });
});
