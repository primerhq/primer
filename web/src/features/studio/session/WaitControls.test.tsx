import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { usePreferences } from "@/stores/preferences";
import type { SessionRow } from "./SessionHeader";
import { WaitControls } from "./WaitControls";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

describe("WaitControls", () => {
  it("counts the subscriptions on one line that opens their tab", async () => {
    vi.mocked(apiGet).mockResolvedValue({
      items: [{ id: "wait-1" }, { id: "sb-1" }],
    });
    usePreferences.setState({
      rightPanelTab: "files",
      rightPanelOpen: false,
      focusMode: false,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const session = {
      id: "sess-1",
      status: "ended",
      parked_state: null,
      parked_until: null,
    } as unknown as SessionRow;

    render(
      <QueryClientProvider client={client}>
        <WaitControls sid="sess-1" session={session} canDecide />
      </QueryClientProvider>,
    );

    await userEvent.click(
      await screen.findByRole("button", { name: "2 subscriptions" }),
    );
    expect(usePreferences.getState()).toMatchObject({
      rightPanelTab: "subscriptions",
      rightPanelOpen: true,
    });
    expect(apiGet).toHaveBeenCalledWith(
      "/sessions/sess-1/waits",
      expect.anything(),
    );
  });
});
