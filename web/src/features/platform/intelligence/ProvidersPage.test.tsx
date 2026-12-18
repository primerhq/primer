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
    await userEvent.type(
      screen.getByLabelText("Base URL"),
      "https://x.invalid/v1",
    );
    await userEvent.type(screen.getByLabelText("Max concurrency"), "2");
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
        expect.objectContaining({ tts_provider_id: "tts-1" }),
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
