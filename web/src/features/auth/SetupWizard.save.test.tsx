import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

beforeEach(() => vi.resetAllMocks());

function renderWizard() {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <SetupWizard onComplete={() => {}} />
    </QueryClientProvider>,
  );
}

async function saveTheProvider(url: string) {
  await userEvent.type(
    await screen.findByPlaceholderText("http://localhost:8080/v1"),
    url,
  );
  await userEvent.click(
    screen.getByRole("button", { name: "Save and continue" }),
  );
}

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
  renderWizard();
  await saveTheProvider("http://new.example/v1");
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  expect(vi.mocked(apiPut).mock.calls[0]).toEqual([
    "/llm_providers/llm-openchat",
    { ...stored, config: { ...stored.config, url: "http://new.example/v1" } },
  ]);
});

type Model = { name: string; context_length?: number };

const size = () => screen.getByRole("spinbutton", { name: /context window/i });

const finish = () =>
  userEvent.click(
    screen.getByRole("button", { name: "Create profile and finish" }),
  );

async function choose(select: string, option: string) {
  await userEvent.click(screen.getByRole("combobox", { name: select }));
  await userEvent.click(await screen.findByRole("option", { name: option }));
}

async function reachStepTwo(models: Model[]) {
  vi.mocked(apiGet).mockImplementation(async (path: string) =>
    path.endsWith("/discovered_models") ? { models } : { items: [] },
  );
  vi.mocked(apiPost).mockResolvedValue({});
  renderWizard();
  await saveTheProvider("http://llm.example/v1");
  await screen.findByRole("combobox", { name: "Model" });
}

const profilePosts = () =>
  vi.mocked(apiPost).mock.calls.filter(([path]) => path === "/model_profiles");

describe("the profile the wizard creates", () => {
  const reported = { name: "model-a", context_length: 200000 };
  const silent = { name: "model-a" };

  it.each([
    ["the reported window", reported, null, null, 200000, null],
    ["a typed window", reported, "64000", null, 64000, null],
    ["32000 when none is reported", silent, null, null, 32000, null],
    ["a picked level", silent, null, "high", 32000, "high"],
    ["off as off", silent, null, "off", 32000, "off"],
  ])(
    "carries %s",
    async (_, model, typed, level, context_length, reasoning) => {
      await reachStepTwo([model]);
      if (typed) {
        await userEvent.clear(size());
        await userEvent.type(size(), typed);
      }
      if (level) await choose("Reasoning", level);
      await finish();
      await waitFor(() => expect(profilePosts()).toHaveLength(1));
      expect(profilePosts()[0]?.[1]).toEqual({
        description: "Default profile created by first-run setup.",
        provider_id: "llm-openchat",
        model_name: "model-a",
        context_length,
        config: { reasoning },
      });
    },
  );

  it("follows the picked model's window until the person types one", async () => {
    await reachStepTwo([reported, { name: "model-b", context_length: 8000 }]);
    await choose("Model", "model-b");
    expect(size()).toHaveValue(8000);
    await userEvent.clear(size());
    await userEvent.type(size(), "4000");
    await choose("Model", "model-a");
    expect(size()).toHaveValue(4000);
    // Saving a provider again starts from what it reports.
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    await userEvent.click(
      screen.getByRole("button", { name: "Save and continue" }),
    );
    await waitFor(() => expect(size()).toHaveValue(200000));
  });

  it.each(["", "0", "1.5"])(
    "refuses a window of '%s' before any post",
    async (typed) => {
      await reachStepTwo([silent]);
      fireEvent.change(size(), { target: { value: typed } });
      await finish();
      expect(
        await screen.findByText(
          "Enter the context window as a whole number above 0.",
        ),
      ).toBeInTheDocument();
      expect(profilePosts()).toHaveLength(0);
    },
  );
});
