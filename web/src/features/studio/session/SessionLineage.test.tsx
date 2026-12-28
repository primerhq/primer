import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { apiGet } from "@/api/client";
import { SessionLineage } from "./SessionLineage";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

it("names the session that started this one, as a link to it", async () => {
  vi.mocked(apiGet).mockImplementation(async (path: string) =>
    path === "/sessions/sess-0"
      ? { id: "sess-0", workspace_id: "ws-2", name: "Plan the release" }
      : {},
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <SessionLineage wid="ws-1" sid="sess-1" parentId="sess-0" canWrite />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const link = await screen.findByRole("link", { name: "Plan the release" });
  expect(link).toHaveAttribute("href", "/studio/w/ws-2/s/sess-0");
});
