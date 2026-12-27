import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiGet, apiPut } from "@/api/client";
import { ProfilesPage } from "./ProfilesPage";
import {
  ACCESS,
  renderPage,
  type Full,
  type Schemas,
} from "../shared/save-test-kit";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

type Profile = Schemas["ModelProfile"];

// A single profile has no members, and a combined one no provider, model,
// window or settings: two rows cover the model between them.
const SINGLE: Full<Omit<Profile, "members">> & { members: null } = {
  id: "prof-full",
  description: "Fast model",
  access: ACCESS,
  kind: "single",
  provider_id: "prov-1",
  model_name: "m-1",
  context_length: 128000,
  members: null,
  strategy: "round_robin",
  failover_point: "mid_stream",
  failover_on: "transient",
  config: { reasoning: "high", extended: { seed: 5 } },
};

const COMBINED: Full<
  Omit<Profile, "provider_id" | "model_name" | "context_length" | "config">
> & {
  provider_id: null;
  model_name: null;
  context_length: null;
  config: { reasoning: null; extended: Record<string, never> };
} = {
  id: "prof-pool",
  description: "A pool",
  access: ACCESS,
  kind: "aggregated",
  provider_id: null,
  model_name: null,
  context_length: null,
  members: ["prof-a", "prof-b"],
  strategy: "round_robin",
  failover_point: "mid_stream",
  failover_on: "transient",
  config: { reasoning: null, extended: {} },
};

function serve(row: { id: string }) {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === `/model_profiles/${row.id}`) return row;
    if (path.startsWith("/model_profiles")) return { items: [row], total: 1 };
    return { items: [], models: [] };
  });
  vi.mocked(apiPut).mockResolvedValue(row);
}

beforeEach(() => vi.clearAllMocks());

async function open(row: { id: string; description: string }) {
  serve(row);
  renderPage(<ProfilesPage />, "profiles", "/platform/profiles");
  await userEvent.click(
    await screen.findByRole("button", { name: `Actions for ${row.id}` }),
  );
  await userEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
  return screen.findByDisplayValue(row.description);
}

const save = () =>
  userEvent.click(screen.getByRole("button", { name: /save changes/i }));

async function sentBody(id: string) {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe(`/model_profiles/${id}`);
  return body;
}

async function choose(select: string, option: string) {
  await userEvent.click(screen.getByRole("combobox", { name: select }));
  await userEvent.click(await screen.findByRole("option", { name: option }));
}

describe("saving a model profile keeps every setting", () => {
  it("sends the row as it was when nothing changed", async () => {
    await open(SINGLE);
    await save();
    expect(await sentBody("prof-full")).toEqual(SINGLE);
  });

  it("changes only the field that was edited", async () => {
    const description = await open(SINGLE);
    await userEvent.clear(description);
    await userEvent.type(description, "Faster");
    await save();
    expect(await sentBody("prof-full")).toEqual({
      ...SINGLE,
      description: "Faster",
    });
  });

  it.each([
    ["off", "off"],
    ["Model default", null],
  ])(
    "saves the picked %s and keeps the other settings",
    async (option, reasoning) => {
      await open(SINGLE);
      await choose("Reasoning", option);
      await save();
      expect(await sentBody("prof-full")).toEqual({
        ...SINGLE,
        config: { reasoning, extended: { seed: 5 } },
      });
    },
  );

  it.each([null, "off", { custom: "turbo" }])(
    "sends a row with reasoning %j as it was when nothing changed",
    async (reasoning) => {
      const row = { ...SINGLE, config: { reasoning, extended: {} } };
      await open(row);
      await save();
      expect(await sentBody("prof-full")).toEqual(row);
    },
  );

  // A combined profile shows a dash for its window and for its reasoning.
  it.each([
    [
      { ...SINGLE, config: { reasoning: null, extended: {} } },
      "Model default",
      1,
    ],
    [COMBINED, "-", 2],
  ])("lists the reasoning of row %#", async (row, shown, times) => {
    serve(row);
    renderPage(<ProfilesPage />, "profiles", "/platform/profiles");
    expect(await screen.findAllByText(shown)).toHaveLength(times);
  });
});

describe("saving a combined profile", () => {
  it("stays combined and asks for no provider or model", async () => {
    const description = await open(COMBINED);
    expect(screen.queryByRole("combobox", { name: "Provider" })).toBeNull();
    expect(screen.queryByLabelText("Model")).toBeNull();
    expect(screen.getByText("prof-a, prof-b")).toBeInTheDocument();
    await userEvent.type(description, " of two");
    await save();
    expect(await sentBody("prof-pool")).toEqual({
      ...COMBINED,
      description: "A pool of two",
    });
  });

  it("sends the row as it was when nothing changed", async () => {
    await open(COMBINED);
    await save();
    expect(await sentBody("prof-pool")).toEqual(COMBINED);
  });
});
