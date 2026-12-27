import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import type { SessionRow } from "./SessionHeader";
import { WaitControls } from "./WaitControls";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

describe("WaitControls", () => {
  it("shows a wait with no time limit without a time", async () => {
    vi.mocked(apiGet).mockResolvedValue({
      items: [
        {
          id: "wait-1",
          tool_name: "subscribe_to_trigger",
          tool_call_id: "tc-1",
          on: "a trigger",
          deadline: null,
          state: "waiting",
        },
      ],
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const session = {
      id: "sess-1",
      status: "waiting",
      parked_state: null,
      parked_until: null,
    } as unknown as SessionRow;

    render(
      <QueryClientProvider client={client}>
        <WaitControls sid="sess-1" session={session} canDecide />
      </QueryClientProvider>,
    );

    const row = await screen.findByTestId("wait-row:wait-1");
    expect(row).toHaveTextContent(/^a triggerStop waiting$/);
  });
});
