import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ProvidersPage } from "./ProvidersPage";
import { CapabilityBanner } from "../shared/CapabilityBanner";
import { apiGet, apiPost, apiPut, apiDelete } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
    apiPut: vi.fn(),
    apiDelete: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);
const mockedPut = vi.mocked(apiPut);
const mockedDelete = vi.mocked(apiDelete);

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ProvidersPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  // Default: empty lists, capabilities with the huggingface extra missing.
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/capabilities")) {
      return {
        version: "1",
        extras: { huggingface: { installed: false } },
        speech: {},
      };
    }
    if (
      path.startsWith("/llm_providers") ||
      path.startsWith("/embedding_providers") ||
      path.startsWith("/ssp")
    ) {
      return { kind: "offset", offset: 0, length: 0, total: 0, items: [] };
    }
    return { items: [], total: 0 };
  });
  mockedPost.mockResolvedValue({ id: "new-one" });
  mockedPut.mockResolvedValue({});
  mockedDelete.mockResolvedValue(undefined);
});

describe("ProvidersPage tabs", () => {
  it("reads the LLM tab from /llm_providers on first paint", async () => {
    renderPage();
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        expect.stringContaining("/llm_providers?limit=50"),
        expect.anything(),
      ),
    );
  });

  it("switching to Embedding reads /embedding_providers", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Embedding" }));
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        expect.stringContaining("/embedding_providers?limit=50"),
        expect.anything(),
      ),
    );
  });

  it("switching to Semantic Search reads /ssp", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Semantic Search" }));
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        expect.stringContaining("/ssp?limit=50"),
        expect.anything(),
      ),
    );
  });

  it("switching to Workspace reads /workspace_providers", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        expect.stringContaining("/workspace_providers?limit=50"),
        expect.anything(),
      ),
    );
  });
});

describe("CapabilityBanner", () => {
  it("warns when the provider backend's extra is not installed", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <CapabilityBanner providerType="huggingface" />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(
        screen.getByText(/huggingface support is not installed/),
      ).toBeInTheDocument(),
    );
  });

  it("stays silent when the extra is installed", async () => {
    mockedGet.mockImplementation(async () => ({
      version: "1",
      extras: { huggingface: { installed: true } },
      speech: {},
    }));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <CapabilityBanner providerType="huggingface" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(mockedGet).toHaveBeenCalled());
    expect(screen.queryByText(/not installed/)).toBeNull();
  });
});

describe("ProvidersPage create and delete", () => {
  it("opens the register sheet and submits a new provider", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: /new llm/i }));
    const registerButton = await screen.findByRole("button", {
      name: /^register$/i,
    });
    await userEvent.click(registerButton);
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/llm_providers",
        expect.objectContaining({ config: expect.any(Object) }),
      ),
    );
  });

  it("bulk-deletes selected providers through the confirm dialog", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      if (path.startsWith("/llm_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: 1,
          total: 1,
          items: [{ id: "prov-1", provider: "ollama", config: {} }],
        };
      }
      return { items: [], total: 0 };
    });
    renderPage();
    await userEvent.click(await screen.findByLabelText("Select prov-1"));
    await userEvent.click(
      screen.getByRole("button", { name: /delete selected/i }),
    );
    await userEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    await waitFor(() =>
      expect(mockedDelete).toHaveBeenCalledWith("/llm_providers/prov-1"),
    );
  });
});

describe("dynamic _types and _test provider forms", () => {
  const LLM_TYPES = {
    openresponses: {
      label: "OpenAI Responses API (openresponses)",
      config_fields: [
        { key: "url", label: "Base URL", type: "url", required: true },
        { key: "api_key", label: "API key (optional)", type: "password" },
        {
          key: "flavor",
          label: "Flavor",
          type: "enum",
          options: ["openai", "lmstudio", "other"],
        },
      ],
      row_fields: [],
      discoverable: true,
      limits: true,
    },
    openchat: {
      label: "OpenAI-compatible Chat Completions (openchat)",
      config_fields: [
        { key: "url", label: "Base URL", type: "url", required: true },
        { key: "api_key", label: "API key (optional)", type: "password" },
      ],
      row_fields: [],
      discoverable: true,
      limits: true,
    },
  };

  beforeEach(() => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.endsWith("/_types")) return LLM_TYPES;
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      if (path.startsWith("/llm_providers")) {
        return { kind: "offset", offset: 0, length: 0, total: 0, items: [] };
      }
      return { items: [], total: 0 };
    });
  });

  it("renders the dynamic config fields from GET _types", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: /new llm/i }));
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        "/llm_providers/_types",
        expect.anything(),
      ),
    );
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    expect(screen.getByLabelText("API key (optional)")).toBeInTheDocument();
    expect(screen.getByLabelText("Flavor")).toBeInTheDocument();
  });

  it("emits a numeric max_concurrency on create so the POST never 422s", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: /new llm/i }));
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    await userEvent.type(
      screen.getByLabelText("Base URL"),
      "https://x.invalid/v1",
    );
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/llm_providers",
        expect.objectContaining({
          config: expect.objectContaining({ url: "https://x.invalid/v1" }),
          limits: expect.objectContaining({ max_concurrency: 4 }),
        }),
      ),
    );
  });

  it("runs the _test connection probe and shows the verdict", async () => {
    // The LLM tab has no _test route; Embedding does.
    mockedGet.mockImplementation(async (path: string) => {
      if (path.endsWith("/_types")) {
        return {
          openai: {
            label: "OpenAI / OpenAI-compatible",
            config_fields: [
              { key: "url", label: "Base URL", type: "url", required: true },
            ],
            row_fields: [
              {
                key: "models",
                label: "Models",
                type: "model_list",
                required: true,
              },
            ],
            discoverable: false,
            limits: true,
          },
        };
      }
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      if (path.startsWith("/embedding_providers")) {
        return { kind: "offset", offset: 0, length: 0, total: 0, items: [] };
      }
      return { items: [], total: 0 };
    });
    mockedPost.mockImplementation(async (path: string) => {
      if (path.endsWith("/_test")) return { ok: true };
      return { id: "new-one" };
    });
    renderPage();
    await userEvent.click(
      await screen.findByRole("tab", { name: "Embedding" }),
    );
    const newButtons = await screen.findAllByRole("button", {
      name: /new embedding/i,
    });
    await userEvent.click(newButtons[newButtons.length - 1] as HTMLElement);
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    await userEvent.click(
      screen.getByRole("button", { name: /test connection/i }),
    );
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/embedding_providers/_test",
        expect.objectContaining({ config: expect.any(Object) }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("test-verdict")).toHaveTextContent(
        "Connection OK",
      ),
    );
  });

  it("maps connection attempts onto max_retries on submit", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: /new llm/i }));
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    // The create form seeds the limit inputs with "4"; clear them first
    // so the typed values replace the defaults.
    await userEvent.clear(screen.getByLabelText("Max concurrency"));
    await userEvent.type(screen.getByLabelText("Max concurrency"), "2");
    await userEvent.clear(screen.getByLabelText("Connection attempts"));
    await userEvent.type(screen.getByLabelText("Connection attempts"), "5");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/llm_providers",
        expect.objectContaining({
          limits: expect.objectContaining({
            max_concurrency: 2,
            max_retries: 4,
          }),
        }),
      ),
    );
  });

  it("shows the Web Fetch tab reading /web_fetch_providers", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Web Fetch" }));
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        expect.stringContaining("/web_fetch_providers?limit=50"),
        expect.anything(),
      ),
    );
  });

  it("keeps limits and row fields out of body.config on submit", async () => {
    // The _types metadata reports a numeric config field and a models
    // row field; neither may leak into the config object.
    mockedGet.mockImplementation(async (path: string) => {
      if (path.endsWith("/_types")) {
        return {
          openresponses: {
            label: "OpenAI Responses API (openresponses)",
            config_fields: [
              { key: "url", label: "Base URL", type: "url", required: true },
              { key: "temperature", label: "Temperature", type: "number" },
            ],
            row_fields: [
              { key: "models", label: "Models", type: "model_list" },
            ],
            discoverable: true,
            limits: true,
          },
        };
      }
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      if (path.startsWith("/llm_providers")) {
        return { kind: "offset", offset: 0, length: 0, total: 0, items: [] };
      }
      return { items: [], total: 0 };
    });
    renderPage();
    // Two "New LLM" buttons exist (the page-level one and the sheet's);
    // click the last one so the sheet opens.
    const newButtons = await screen.findAllByRole("button", {
      name: /new llm/i,
    });
    await userEvent.click(newButtons[newButtons.length - 1] as HTMLElement);
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    await userEvent.type(
      screen.getByLabelText("Base URL"),
      "https://x.invalid/v1",
    );
    await userEvent.type(screen.getByLabelText("Temperature"), "0.7");
    await userEvent.type(screen.getByLabelText("Models"), "gpt-test");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/llm_providers",
        expect.objectContaining({
          config: expect.objectContaining({
            url: "https://x.invalid/v1",
            temperature: 0.7,
          }),
          models: [{ name: "gpt-test" }],
          limits: expect.objectContaining({ max_concurrency: 4 }),
        }),
      ),
    );
    const [, body] = mockedPost.mock.calls.find(
      (call) => call[0] === "/llm_providers",
    ) as [string, Record<string, unknown>];
    expect(body.config).not.toHaveProperty("max_concurrency");
    expect(body.config).not.toHaveProperty("connection_attempts");
    expect(body.config).not.toHaveProperty("models");
    expect(body.config).not.toHaveProperty("default_model");
  });

  it("shows the discover action when _types reports discoverable", async () => {
    renderPage();
    const newButtons = await screen.findAllByRole("button", {
      name: /new llm/i,
    });
    await userEvent.click(newButtons[newButtons.length - 1] as HTMLElement);
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    // _types has loaded and reports discoverable: true for this backend.
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /test & discover models/i }),
      ).toBeInTheDocument(),
    );
  });

  it("hydrates limits into the typed inputs on edit without opening Advanced JSON", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.endsWith("/_types")) return LLM_TYPES;
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      if (path.startsWith("/llm_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: 1,
          total: 1,
          items: [
            {
              id: "prov-1",
              provider: "openresponses",
              config: { url: "https://x.invalid/v1" },
              limits: { max_concurrency: 2, max_retries: 4 },
            },
          ],
        };
      }
      return { items: [], total: 0 };
    });
    renderPage();
    await userEvent.click(await screen.findByLabelText("Edit prov-1"));
    await waitFor(() =>
      expect(screen.getByLabelText("Max concurrency")).toHaveValue(2),
    );
    expect(screen.getByLabelText("Connection attempts")).toHaveValue(5);
    // The limits block lives in the typed inputs, so the advanced pane
    // stays closed and carries no JSON.
    expect(
      screen.queryByRole("button", { name: /advanced options/i }),
    ).toBeInTheDocument();
    const advanced = screen.getByRole("button", {
      name: /advanced options/i,
    });
    expect(advanced).toHaveAttribute("aria-expanded", "false");
  });
});

describe("remote machine provider", () => {
  const ACCESS = {
    owners: [],
    grants: { "user-2": "read" },
    public: false,
    public_tools: [],
    members: ["u:user-2"],
    rev: 3,
  };

  function listRows(rows: Array<Record<string, unknown>>) {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      if (path.startsWith("/workspace_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: rows.length,
          total: rows.length,
          items: rows,
        };
      }
      return { items: [], total: 0 };
    });
  }

  async function openCreate() {
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
    const newButtons = await screen.findAllByRole("button", {
      name: /new workspace/i,
    });
    await userEvent.click(newButtons[newButtons.length - 1] as HTMLElement);
  }

  async function pickKind(name: string) {
    await userEvent.click(
      screen.getByRole("combobox", { name: "Provider backend" }),
    );
    await userEvent.click(await screen.findByRole("option", { name }));
  }

  it("registers a machine from its name alone", async () => {
    await openCreate();
    await pickKind("Remote machine");
    expect(screen.queryByLabelText("Base URL")).toBeNull();
    expect(screen.queryByLabelText("API key")).toBeNull();
    expect(
      screen.queryByRole("button", { name: /advanced options/i }),
    ).toBeNull();

    await userEvent.type(screen.getByLabelText("Machine name"), " office-pc ");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));

    await waitFor(() => expect(mockedPost).toHaveBeenCalled());
    expect(mockedPost.mock.calls[0]).toEqual([
      "/workspace_providers",
      {
        provider: "remote",
        config: { kind: "remote", machine_name: "office-pc" },
      },
    ]);
  });

  it("does not register a machine without a name", async () => {
    await openCreate();
    await pickKind("Remote machine");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));

    expect(await screen.findByText("Name the machine")).toBeInTheDocument();
    expect(mockedPost).not.toHaveBeenCalled();
  });

  it("leaves the machine name behind when another backend is picked", async () => {
    await openCreate();
    await pickKind("Remote machine");
    await userEvent.type(screen.getByLabelText("Machine name"), "office-pc");
    await pickKind("container");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));

    await waitFor(() => expect(mockedPost).toHaveBeenCalled());
    const [, body] = mockedPost.mock.calls[0] as [
      string,
      { provider: string; config: Record<string, unknown> },
    ];
    expect(body.provider).toBe("container");
    expect(body.config).not.toHaveProperty("machine_name");
  });

  it("sends every field the row holds when an edit is saved", async () => {
    const config = {
      kind: "remote",
      machine_name: "office-pc",
      // Stands for a setting this form has no field for.
      later_setting: "kept",
    };
    const row = {
      id: "wp-1",
      provider: "remote",
      config,
      access: ACCESS,
      secret_referrer: null,
    };
    listRows([row]);
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
    await userEvent.click(await screen.findByLabelText("Edit wp-1"));
    const name = await screen.findByLabelText("Machine name");
    expect(name).toHaveValue("office-pc");

    await userEvent.clear(name);
    await userEvent.type(name, "lab-pc");
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    expect(mockedPut.mock.calls[0]).toEqual([
      "/workspace_providers/wp-1",
      { ...row, config: { ...config, machine_name: "lab-pc" } },
    ]);
  });
});

describe("active config bars", () => {
  it("the TTS tab reads and saves /speech_active_config", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/speech_active_config") {
        return {
          stt_provider_id: null,
          tts_provider_id: "tts-1",
          tts_voice: "alloy",
        };
      }
      if (path.startsWith("/tts_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: 1,
          total: 1,
          items: [{ id: "tts-1", provider: "openai" }],
        };
      }
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      return { items: [], total: 0 };
    });
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "TTS" }));
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        "/speech_active_config",
        expect.anything(),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("active-speech-bar")).toBeInTheDocument(),
    );
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() =>
      expect(mockedPut).toHaveBeenCalledWith(
        "/speech_active_config",
        // The whole singleton is replaced: the untouched stt field is
        // preserved from the current read, never wiped.
        expect.objectContaining({
          tts_provider_id: "tts-1",
          stt_provider_id: null,
          tts_voice: "alloy",
        }),
      ),
    );
  });

  it("never renders an empty-value option in the active selects", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/speech_active_config") {
        return {
          stt_provider_id: "stt-1",
          tts_provider_id: null,
          tts_voice: null,
        };
      }
      if (path.startsWith("/stt_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: 1,
          total: 1,
          items: [{ id: "stt-1", provider: "openai" }],
        };
      }
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      return { items: [], total: 0 };
    });
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "ASR" }));
    await waitFor(() =>
      expect(screen.getByTestId("active-speech-bar")).toBeInTheDocument(),
    );
    // Radix forbids an empty-string item value: open the select and
    // assert every rendered option carries a non-empty label and the
    // "None" sentinel option exists alongside the providers.
    const trigger = screen.getByRole("combobox", {
      name: "Active STT provider",
    });
    await userEvent.click(trigger);
    const options = await screen.findAllByRole("option");
    expect(options.length).toBeGreaterThan(1);
    for (const option of options) {
      expect(option.textContent?.trim() ?? "").not.toBe("");
    }
    expect(screen.getByRole("option", { name: "None" })).toBeInTheDocument();
    // The "None" option exists and selects cleanly.
    await userEvent.click(screen.getByRole("option", { name: "None" }));
    await waitFor(() => expect(mockedPut).not.toHaveBeenCalled());
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() =>
      expect(mockedPut).toHaveBeenCalledWith(
        "/speech_active_config",
        expect.objectContaining({ stt_provider_id: null }),
      ),
    );
  });

  it("the artifact storage tab reads and saves /artifact_storage_active_config", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/artifact_storage_active_config") {
        return { provider_id: "artifact-storage-default" };
      }
      if (path.startsWith("/artifact_storage_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: 1,
          total: 1,
          items: [{ id: "artifact-storage-default", provider: "db" }],
        };
      }
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      return { items: [], total: 0 };
    });
    renderPage();
    await userEvent.click(
      screen.getByRole("tab", { name: "Artifact Storage" }),
    );
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        "/artifact_storage_active_config",
        expect.anything(),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("active-artifact-bar")).toBeInTheDocument(),
    );
  });

  it("the row menu offers Invalidate cache on the LLM tab", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.startsWith("/llm_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: 1,
          total: 1,
          items: [{ id: "prov-1", provider: "ollama", config: {} }],
        };
      }
      if (path.startsWith("/capabilities")) {
        return { version: "1", extras: {}, speech: {} };
      }
      return { items: [], total: 0 };
    });
    renderPage();
    await userEvent.click(await screen.findByLabelText("Actions for prov-1"));
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Invalidate cache" }),
    );
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/llm_providers/prov-1/invalidate",
        expect.anything(),
      ),
    );
  });
});
