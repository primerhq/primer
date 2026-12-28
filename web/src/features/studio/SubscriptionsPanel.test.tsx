import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { Subscription } from "@/api/types";
import { useToastStore } from "@/components/ui";
import { usePreferences } from "@/stores/preferences";
import { StudioRightPanel } from "./StudioRightPanel";
import { resetTabsStore, useTabsStore } from "./tabs/tabs-store";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

const ON = "session.replied where session_id is sess-3f9a";

function row(over: Partial<Subscription> = {}): Subscription {
  return {
    id: "wait-1",
    tool_name: "wait_for_event",
    on: ON,
    repeat: false,
    state: "waiting",
    fired_count: 0,
    can_cancel: true,
    ...over,
  };
}

function openSession(sid: string): void {
  useTabsStore
    .getState()
    .openTab(
      { id: sid, kind: "session", workspaceId: "ws-1", ref: sid, title: sid },
      { promote: true },
    );
}

function serve(bySession: Record<string, Subscription[]>): void {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    const sid = /^\/sessions\/([^/]+)\/waits$/.exec(path)?.[1];
    if (sid != null) return { items: bySession[sid] ?? [] };
    return { id: "sess-3f9a", workspace_id: "ws-2" };
  });
}

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>;
}

function renderPanel(): QueryClient {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <StudioRightPanel workspaceId="ws-1" />
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

const menuLabels = async () =>
  (await screen.findAllByRole("menuitem")).map((item) => item.textContent);

beforeEach(() => {
  resetTabsStore();
  usePreferences.setState({ rightPanelTab: "subscriptions" });
  useToastStore.setState({ toasts: [] });
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiPost).mockReset();
  vi.mocked(apiPost).mockResolvedValue({ items: [] });
});

describe("the Subscriptions tab", () => {
  it("lists what can wake the session in front, with the count, and follows another one", async () => {
    serve({
      "sess-a": [row({ description: "Watch the reviewer" })],
      "sess-b": [
        row({
          id: "sb-1",
          tool_name: "trigger",
          on: "every fire of Nightly",
          repeat: true,
        }),
        row({ id: "wait-2", on: "changes to reports/" }),
      ],
    });
    openSession("sess-a");
    renderPanel();
    expect(await screen.findByText("Watch the reviewer")).toBeInTheDocument();
    expect(screen.getByText(ON)).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Subscriptions 1" }),
    ).toBeInTheDocument();

    act(() => openSession("sess-b"));
    expect(await screen.findByText("changes to reports/")).toBeInTheDocument();
    expect(screen.getByText("from a trigger")).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Subscriptions 2" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Watch the reviewer")).toBeNull();
  });

  it.each([
    [
      "a repeating wait that fired",
      row({
        repeat: true,
        fired_count: 4,
        last_fired_at: new Date(Date.now() - 120_000).toISOString(),
      }),
      /^every time, fired 4 times, last 2m ago$/,
    ],
    [
      "a repeating wait that has not",
      row({ repeat: true }),
      /^every time, not fired yet$/,
    ],
    [
      "a wait for one event",
      row({ created_at: new Date().toISOString() }),
      /^once, since \d/,
    ],
  ])("says how often for %s", async (_case, item, words) => {
    serve({ "sess-a": [item] });
    openSession("sess-a");
    renderPanel();
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  it("offers the same menu by right click and by the button, and cancels at once", async () => {
    serve({ "sess-a": [row({ waits_for_session: "sess-3f9a" })] });
    openSession("sess-a");
    renderPanel();
    const labels = [
      "Cancel subscription",
      "Open the session it waits for",
      "Copy id",
    ];

    fireEvent.contextMenu(await screen.findByTestId("subscription:wait-1"));
    expect(await menuLabels()).toEqual(labels);
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menuitem")).toBeNull());

    await userEvent.click(screen.getByRole("button", { name: /^Actions for/ }));
    expect(await menuLabels()).toEqual(labels);
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Cancel subscription" }),
    );

    expect(apiPost).toHaveBeenCalledWith(
      "/sessions/sess-a/waits/wait-1/cancel",
      { reason: null },
    );
    await waitFor(() =>
      expect(useToastStore.getState().toasts.map((t) => t.message)).toEqual([
        "Subscription cancelled",
      ]),
    );
  });

  it("shows no cancel entry to someone who may not cancel", async () => {
    serve({ "sess-a": [row({ can_cancel: false })] });
    openSession("sess-a");
    renderPanel();
    fireEvent.contextMenu(await screen.findByTestId("subscription:wait-1"));
    expect(await menuLabels()).toEqual(["Copy id"]);
  });

  it("opens the session it waits for, in that session's workspace", async () => {
    serve({ "sess-a": [row({ waits_for_session: "sess-3f9a" })] });
    openSession("sess-a");
    renderPanel();
    fireEvent.contextMenu(await screen.findByTestId("subscription:wait-1"));
    await userEvent.click(
      await screen.findByRole("menuitem", {
        name: "Open the session it waits for",
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("where")).toHaveTextContent(
        "/studio/w/ws-2/s/sess-3f9a",
      ),
    );
  });

  it("asks for a session when none is in front", async () => {
    renderPanel();
    expect(
      await screen.findByText(
        "Open a session to see what it is subscribed to.",
      ),
    ).toBeInTheDocument();
    expect(apiGet).not.toHaveBeenCalled();
  });

  it("says so when the session has none", async () => {
    serve({});
    openSession("sess-a");
    renderPanel();
    expect(await screen.findByText("No subscriptions")).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Subscriptions" }),
    ).toBeInTheDocument();
  });

  it("says so when the first read fails, and keeps the list when a later one does", async () => {
    vi.mocked(apiGet).mockRejectedValue(new Error("down"));
    openSession("sess-a");
    const client = renderPanel();
    expect(
      await screen.findByText("Could not load the subscriptions"),
    ).toBeInTheDocument();

    serve({ "sess-a": [row()] });
    await act(() => client.invalidateQueries());
    expect(
      await screen.findByTestId("subscription:wait-1"),
    ).toBeInTheDocument();

    vi.mocked(apiGet).mockRejectedValue(new Error("down"));
    await act(() => client.invalidateQueries());
    await waitFor(() =>
      expect(
        client.getQueryState(queryKeys.sessionWaits("sess-a"))?.status,
      ).toBe("error"),
    );
    expect(screen.getByTestId("subscription:wait-1")).toBeInTheDocument();
  });

  it("reads the list again when the tab is shown", async () => {
    serve({ "sess-a": [row()] });
    openSession("sess-a");
    renderPanel();
    await screen.findByTestId("subscription:wait-1");

    serve({ "sess-a": [row({ id: "wait-2" })] });
    await userEvent.click(screen.getByRole("tab", { name: "Audit" }));
    await userEvent.click(screen.getByRole("tab", { name: /^Subscriptions/ }));
    expect(
      await screen.findByTestId("subscription:wait-2"),
    ).toBeInTheDocument();
  });
});
