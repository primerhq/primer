import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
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
    ["262144 when none is reported", silent, null, null, 262144, null],
    ["a picked level", silent, null, "high", 262144, "high"],
    ["off as off", silent, null, "off", 262144, "off"],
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
        id: "default",
        description: "Default profile created by first-run setup.",
        provider_id: "llm-openchat",
        model_name: "model-a",
        context_length,
        config: { reasoning },
      });
    },
  );

  it.each([
    ["replaces its own", "Default profile created by first-run setup.", 1, 1],
    ["leaves a hand-made", "My own profile", 0, 2],
  ])(
    "%s profile that already has the name",
    async (_, description, puts, posts) => {
      await reachStepTwo([reported]);
      vi.mocked(apiGet).mockResolvedValue({ id: "default", description });
      vi.mocked(apiPost).mockImplementation(async (path, body) => {
        if (!(body as { id?: string } | undefined)?.id) return {};
        throw new ApiError({
          status: 409,
          title: "Conflict",
          detail: `${path}: exists`,
        });
      });
      await finish();
      await waitFor(() =>
        expect(apiPost).toHaveBeenLastCalledWith("/setup/seed"),
      );
      const body = profilePosts()[0]?.[1] as object;
      expect(vi.mocked(apiPut).mock.calls).toEqual(
        Array(puts).fill(["/model_profiles/default", body]),
      );
      expect(profilePosts()).toHaveLength(posts);
      // The second one goes without an id, so the server names it.
      if (posts > 1)
        expect(profilePosts()[1]?.[1]).toEqual({ ...body, id: undefined });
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

const save = () =>
  userEvent.click(screen.getByRole("button", { name: "Save and continue" }));

const posts = () => vi.mocked(apiPost).mock.calls;

// The wizard on an empty install, with every question answering `models`.
async function pickRuntime(label: string, models: Model[]) {
  vi.mocked(apiGet).mockResolvedValue({ items: [] });
  vi.mocked(apiPost).mockImplementation(async (path: string) =>
    path === "/llm_providers/_discover_models" ? { models } : {},
  );
  renderWizard();
  await screen.findByRole("combobox", { name: "Provider type" });
  await choose("Provider type", label);
}

it("lists API providers and agent providers under their own headings", async () => {
  vi.mocked(apiGet).mockResolvedValue({ items: [] });
  renderWizard();
  await userEvent.click(
    await screen.findByRole("combobox", { name: "Provider type" }),
  );
  const listed = (name: string) =>
    within(screen.getByRole("group", { name }))
      .getAllByRole("option")
      .map((option) => option.textContent);
  await screen.findByRole("option", { name: "Codex" });
  expect(listed("API providers")).toEqual([
    "OpenAI-compatible (OpenChat)",
    "Ollama",
    "Anthropic",
    "Google Gemini",
    "OpenRouter",
  ]);
  expect(listed("Agent providers")).toEqual([
    "Claude Code",
    "Codex",
    "Antigravity",
  ]);
});

describe("an agent runtime", () => {
  it.each([
    ["claude_code", "Claude Code", "claude"],
    ["codex", "Codex", "codex"],
    ["antigravity", "Antigravity", "agy"],
  ])(
    "%s is asked for its models and then saved, with no URL or key",
    async (provider, label, program) => {
      await pickRuntime(label, [{ name: "model-a" }]);
      expect(screen.queryByLabelText(/^URL/)).not.toBeInTheDocument();
      expect(screen.queryByLabelText(/^API key/)).not.toBeInTheDocument();
      expect(
        screen.queryByRole("combobox", { name: "API flavor" }),
      ).not.toBeInTheDocument();
      expect(screen.getByPlaceholderText(program)).toBeInTheDocument();
      expect(
        screen.getByText(/everyone with an account on this primer/),
      ).toBeInTheDocument();

      await save();
      await screen.findByRole("combobox", { name: "Model" });
      const id = `llm-${provider}`;
      expect(posts()).toEqual([
        ["/llm_providers/_discover_models", { provider, config: {} }],
        [
          "/llm_providers",
          { id, provider, config: {}, limits: { max_concurrency: 4 } },
        ],
      ]);
      // Step 2 lists what that one question answered.
      expect(
        vi
          .mocked(apiGet)
          .mock.calls.filter(([path]) => path.endsWith("/discovered_models")),
      ).toEqual([]);

      await finish();
      await waitFor(() => expect(profilePosts()).toHaveLength(1));
      expect(profilePosts()[0]?.[1]).toMatchObject({
        provider_id: id,
        model_name: "model-a",
      });
    },
  );

  it("sends a typed CLI path in the question and in the saved row", async () => {
    await pickRuntime("Claude Code", [{ name: "model-a" }]);
    await userEvent.type(
      screen.getByPlaceholderText("claude"),
      " /opt/bin/claude ",
    );
    await save();
    await screen.findByRole("combobox", { name: "Model" });
    const config = { binary_path: "/opt/bin/claude" };
    expect(posts()[0]?.[1]).toEqual({ provider: "claude_code", config });
    expect(posts()[1]?.[1]).toMatchObject({ config });
  });

  it("over a stored row writes the program over the old path when the field is blank", async () => {
    await pickRuntime("Claude Code", [{ name: "model-a" }]);
    const stored = {
      id: "llm-claude_code",
      provider: "claude_code",
      config: { binary_path: "/old/claude", pass_env: ["HTTPS_PROXY"] },
    };
    vi.mocked(apiGet).mockResolvedValue(stored);
    vi.mocked(apiPost).mockImplementation(async (path: string) => {
      if (path === "/llm_providers") {
        throw new ApiError({
          status: 409,
          title: "Conflict",
          detail: "exists",
        });
      }
      return { models: [{ name: "model-a" }] };
    });
    vi.mocked(apiPut).mockResolvedValue(stored);
    await save();
    await screen.findByRole("combobox", { name: "Model" });
    expect(vi.mocked(apiPut).mock.calls[0]?.[1]).toMatchObject({
      config: { binary_path: "claude", pass_env: ["HTTPS_PROXY"] },
    });
  });

  it("forgets the found models and the CLI path when the type changes", async () => {
    await pickRuntime("Claude Code", [{ name: "model-a" }]);
    await userEvent.type(
      screen.getByPlaceholderText("claude"),
      "/opt/bin/claude",
    );
    await userEvent.click(screen.getByRole("button", { name: "Check models" }));
    await screen.findByText(/Found 1 model/);
    await choose("Provider type", "Codex");
    expect(screen.queryByText(/Found 1 model/)).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("codex")).toHaveValue("");
  });

  it("that cannot be asked stays on step 1 and saves nothing", async () => {
    await pickRuntime("Codex", []);
    vi.mocked(apiPost).mockRejectedValue(
      new ApiError({
        status: 400,
        title: "Bad Request",
        detail: "codex CLI on host-a: not logged in",
      }),
    );
    await save();
    expect(
      await screen.findByText(/codex CLI on host-a: not logged in/),
    ).toBeInTheDocument();
    expect(screen.getByPlaceholderText("codex")).toBeInTheDocument();
    expect(posts().map(([path]) => path)).toEqual([
      "/llm_providers/_discover_models",
    ]);
  });
});

it("shows no form while the saved provider is still answering", async () => {
  let answer: (models: { models: Model[] }) => void = () => {};
  vi.mocked(apiGet).mockImplementation(async (path: string) =>
    path.endsWith("/discovered_models")
      ? new Promise((resolve) => {
          answer = resolve;
        })
      : { items: [] },
  );
  vi.mocked(apiPost).mockResolvedValue({});
  renderWizard();
  await saveTheProvider("http://llm.example/v1");
  await screen.findByText("Asking the provider for its models.");
  expect(screen.queryByPlaceholderText("model name")).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Back" }),
  ).not.toBeInTheDocument();
  answer({ models: [] });
  expect(await screen.findByPlaceholderText("model name")).toBeInTheDocument();
});

it("shows why a saved model server could not be asked, and picks no model", async () => {
  let probes = 0;
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (!path.endsWith("/discovered_models")) return { items: [] };
    probes += 1;
    if (probes === 1) return { models: [{ name: "model-a" }] };
    throw new ApiError({
      status: 400,
      title: "Bad Request",
      detail: "the server at that URL did not answer",
    });
  });
  vi.mocked(apiPost).mockImplementation(async (path: string) =>
    path === "/llm_providers/_discover_models"
      ? { models: [{ name: "model-b" }] }
      : {},
  );
  renderWizard();
  await saveTheProvider("http://llm.example/v1");
  await screen.findByRole("combobox", { name: "Model" });

  // Another provider, listed from the form, then saved.
  await userEvent.click(screen.getByRole("button", { name: "Back" }));
  await choose("Provider type", "Ollama");
  await userEvent.click(screen.getByRole("button", { name: "Check models" }));
  await screen.findByText(/Found 1 model/);
  await save();

  expect(
    await screen.findByText(/the server at that URL did not answer/),
  ).toBeInTheDocument();
  expect(await screen.findByPlaceholderText("model name")).toHaveValue("");
});
