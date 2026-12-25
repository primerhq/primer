import { expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, apiGet, apiPost, apiPut } from "@/api/client";
import { SetupWizard } from "./SetupWizard";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

it("keeps the stored key and limits when the provider exists and no key is typed", async () => {
  const stored = {
    id: "llm-openchat",
    provider: "openchat",
    config: {
      url: "http://old.example/v1",
      api_key: "**********",
      flavor: "openai",
    },
    limits: { max_concurrency: 1 },
  };
  vi.mocked(apiGet).mockImplementation(async (path: string) =>
    path === "/llm_providers/llm-openchat"
      ? stored
      : { items: [], models: [{ name: "model-a" }] },
  );
  vi.mocked(apiPost).mockRejectedValue(
    new ApiError({ status: 409, title: "Conflict", detail: "exists" }),
  );
  vi.mocked(apiPut).mockResolvedValue(stored);
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <SetupWizard onComplete={() => {}} />
    </QueryClientProvider>,
  );
  await userEvent.type(
    await screen.findByPlaceholderText("http://localhost:8080/v1"),
    "http://new.example/v1",
  );
  await userEvent.click(
    screen.getByRole("button", { name: "Save and continue" }),
  );
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  expect(vi.mocked(apiPut).mock.calls[0]).toEqual([
    "/llm_providers/llm-openchat",
    { ...stored, config: { ...stored.config, url: "http://new.example/v1" } },
  ]);
});
