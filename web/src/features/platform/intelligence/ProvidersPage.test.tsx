import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

  it("sends the retry delay it was given", async () => {
    renderPage();
    const newButtons = await screen.findAllByRole("button", {
      name: /new llm/i,
    });
    await userEvent.click(newButtons[newButtons.length - 1] as HTMLElement);
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    const delay = screen.getByLabelText("Retry delay");
    expect(
      screen.getByText("Wait before each retry: between this and twice this."),
    ).toHaveAttribute("id", delay.getAttribute("aria-describedby") ?? "");
    await userEvent.type(delay, "7");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/llm_providers",
        expect.objectContaining({
          limits: expect.objectContaining({ retry_delay_seconds: 7 }),
        }),
      ),
    );
  });

  it("sends the backoff-after-all-retries the LLM form was given", async () => {
    renderPage();
    const newButtons = await screen.findAllByRole("button", {
      name: /new llm/i,
    });
    await userEvent.click(newButtons[newButtons.length - 1] as HTMLElement);
    await waitFor(() =>
      expect(screen.getByLabelText("Base URL")).toBeInTheDocument(),
    );
    const backoff = screen.getByLabelText("Backoff after all retries");
    expect(
      screen.getByText(
        "When every retry failed, wait this long and start again.",
      ),
    ).toHaveAttribute("id", backoff.getAttribute("aria-describedby") ?? "");
    await userEvent.type(backoff, "300");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/llm_providers",
        expect.objectContaining({
          limits: expect.objectContaining({ retry_backoff_seconds: 300 }),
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
      const row = {
        id: "prov-1",
        provider: "openresponses",
        config: { url: "https://x.invalid/v1" },
        limits: { max_concurrency: 2, max_retries: 4 },
      };
      if (path === "/llm_providers/prov-1") return row;
      if (path.startsWith("/llm_providers")) {
        return {
          kind: "offset",
          offset: 0,
          length: 1,
          total: 1,
          items: [row],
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
      const one = rows.find((r) => path === `/workspace_providers/${r.id}`);
      if (one) return one;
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

const K8S_ROW = {
  id: "k8s-1",
  provider: "kubernetes",
  config: {
    kind: "kubernetes",
    variant: "system",
    connection: {
      kind: "kubeconfig",
      path: "/home/op/.kube/config",
      context: "lab",
    },
    namespace: "workspaces",
    reachability: { kind: "in_cluster" },
    image_pull_secrets: ["regcred"],
    default_deny_egress: true,
  },
  access: { owners: [], grants: {}, public: false, rev: 1 },
  secret_referrer: null,
};

function listK8s(rows: Array<Record<string, unknown>>) {
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/capabilities")) {
      return { version: "1", extras: {}, speech: {} };
    }
    const one = rows.find((r) => path === `/workspace_providers/${r.id}`);
    if (one) return one;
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

// The edit form is filled, and Save enabled, once the row has been read.
const loaded = () =>
  waitFor(() =>
    expect(screen.getByRole("button", { name: /save changes/i })).toBeEnabled(),
  );

async function openEdit(row: Record<string, unknown> = K8S_ROW) {
  listK8s([row]);
  renderPage();
  await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
  await userEvent.click(await screen.findByLabelText("Edit k8s-1"));
  await loaded();
}

async function openCreateK8s() {
  renderPage();
  await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
  const buttons = await screen.findAllByRole("button", {
    name: /new workspace/i,
  });
  await userEvent.click(buttons[buttons.length - 1] as HTMLElement);
  await userEvent.click(
    screen.getByRole("combobox", { name: "Provider backend" }),
  );
  await userEvent.click(
    await screen.findByRole("option", { name: "kubernetes" }),
  );
}

const reachabilitySelect = () =>
  screen.getByRole("combobox", { name: "Reachability" });

describe("Kubernetes provider reachability", () => {
  // A new Kubernetes provider defaults to a kubeconfig connection, so the
  // fourth reachability choice is visible and pickable right away.
  it("offers port_forward as a fourth reachability choice", async () => {
    await openCreateK8s();
    await userEvent.click(reachabilitySelect());

    const option = await screen.findByRole("option", { name: /port_forward/ });
    expect(option).not.toHaveAttribute("aria-disabled", "true");
    expect(option).toHaveTextContent(
      "kubectl must be installed where primer runs",
    );
  });

  it("disables port_forward when the connection is not a kubeconfig, and says so", async () => {
    await openCreateK8s();
    // Switch the connection to in-cluster: port_forward is then refused, with
    // the reason in words (kubectl would need the token in a file).
    await userEvent.click(screen.getByRole("combobox", { name: "Connection" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "in_cluster" }),
    );
    await userEvent.click(reachabilitySelect());

    const option = await screen.findByRole("option", { name: /port_forward/ });
    expect(option).toHaveAttribute("aria-disabled", "true");
    expect(option).toHaveTextContent(/kubeconfig/);
  });

  it("picks port_forward once the connection is a kubeconfig", async () => {
    await openCreateK8s();
    // Leave it in-cluster, then switch back to kubeconfig; port_forward is
    // pickable again.
    await userEvent.click(screen.getByRole("combobox", { name: "Connection" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "in_cluster" }),
    );
    await userEvent.click(screen.getByRole("combobox", { name: "Connection" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "kubeconfig" }),
    );

    await userEvent.click(reachabilitySelect());
    const option = await screen.findByRole("option", { name: /port_forward/ });
    expect(option).not.toHaveAttribute("aria-disabled", "true");
    await userEvent.click(option);

    expect(reachabilitySelect()).toHaveTextContent(/port_forward/i);
  });

  it("sends the chosen reachability with the rest of the config", async () => {
    await openCreateK8s();
    await userEvent.type(
      screen.getByLabelText("Kubeconfig path"),
      "/home/op/.kube/config",
    );
    await userEvent.type(screen.getByLabelText("Namespace"), "workspaces");
    await userEvent.click(reachabilitySelect());
    await userEvent.click(
      await screen.findByRole("option", { name: /port_forward/ }),
    );

    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));

    await waitFor(() => expect(mockedPost).toHaveBeenCalled());
    const [, body] = mockedPost.mock.calls[0] as [
      string,
      { provider: string; config: Record<string, unknown> },
    ];
    expect(body.provider).toBe("kubernetes");
    expect(body.config.reachability).toEqual({
      kind: "port_forward",
      kubectl: "kubectl",
    });
    expect(body.config.connection).toEqual({
      kind: "kubeconfig",
      path: "/home/op/.kube/config",
      context: null,
    });
  });

  it("keeps every stored field when only the namespace changes", async () => {
    await openEdit();
    const namespace = await screen.findByLabelText("Namespace");
    expect(namespace).toHaveValue("workspaces");
    await userEvent.clear(namespace);
    await userEvent.type(namespace, "staging");
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    const [, body] = mockedPut.mock.calls[0] as [
      string,
      { config: Record<string, unknown> },
    ];
    // Every stored field comes back unchanged: connection, reachability,
    // variant, image_pull_secrets and default_deny_egress; only the namespace
    // changed.
    expect(body.config).toEqual({ ...K8S_ROW.config, namespace: "staging" });
    expect(body.config.reachability).toEqual({ kind: "in_cluster" });
    expect(body.config.connection).toEqual({
      kind: "kubeconfig",
      path: "/home/op/.kube/config",
      context: "lab",
    });
  });
});

describe("Kubernetes provider advanced options pane", () => {
  const GATEWAY_ROW = {
    id: "k8s-gw",
    provider: "kubernetes",
    config: {
      kind: "kubernetes",
      variant: "system",
      connection: { kind: "in_cluster" },
      namespace: "workspaces",
      reachability: {
        kind: "gateway_httproute",
        gateway: { name: "primer-gw", namespace: null },
        routing: {
          kind: "hostname",
          hostname_template: "ws.example.test",
        },
        scheme: "ws",
        external_port: 8080,
        backend_port: 5959,
      },
      image_pull_secrets: [],
      default_deny_egress: false,
    },
    access: { owners: [], grants: {}, public: false, rev: 1 },
    secret_referrer: null,
  };

  async function openPane() {
    const toggle = screen.getByRole("button", { name: /advanced options/i });
    // A gateway row auto-opens the pane on hydrate; only click when closed.
    if (toggle.getAttribute("aria-expanded") !== "true") {
      await userEvent.click(toggle);
    }
    return await screen.findByLabelText("Backend-specific options (JSON)");
  }

  it("carries a key the pane holds that no typed field owns", async () => {
    await openEdit();
    const pane = await openPane();
    // A key no typed field owns rides back under the typed fields. (The
    // pane text goes through fireEvent: userEvent parses "{" as a key.)
    fireEvent.change(pane, { target: { value: '{"future_setting": "kept"}' } });
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    const [, body] = mockedPut.mock.calls[0] as [
      string,
      { config: Record<string, unknown> },
    ];
    expect(body.config.future_setting).toBe("kept");
    // The typed fields still win over the pane for their own keys.
    expect(body.config.namespace).toBe("workspaces");
  });

  it("drops a key the person deletes from the pane", async () => {
    listK8s([
      {
        ...GATEWAY_ROW,
        config: {
          ...GATEWAY_ROW.config,
          future_setting: "kept",
        },
      },
    ]);
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
    await userEvent.click(await screen.findByLabelText("Edit k8s-gw"));
    await loaded();
    const pane = await openPane();
    // The row carried future_setting; the pane is the source of truth now.
    const parsed = JSON.parse((pane as HTMLTextAreaElement).value) as Record<
      string,
      unknown
    >;
    expect(parsed).toHaveProperty("future_setting");
    delete parsed.future_setting;
    fireEvent.change(pane, {
      target: { value: JSON.stringify(parsed, null, 2) },
    });
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    const [, body] = mockedPut.mock.calls[0] as [
      string,
      { config: Record<string, unknown> },
    ];
    expect(body.config).not.toHaveProperty("future_setting");
  });

  it("refuses text that is not a JSON object and blocks the save", async () => {
    await openEdit();
    const pane = await openPane();
    await userEvent.clear(pane);
    await userEvent.type(pane, "not json at all");
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(/JSON/i);
    expect(mockedPut).not.toHaveBeenCalled();
  });

  it("opens a closed pane when the save is refused for bad JSON", async () => {
    await openEdit();
    const pane = await openPane();
    await userEvent.clear(pane);
    await userEvent.type(pane, "not json at all");
    await userEvent.click(
      screen.getByRole("button", { name: /advanced options/i }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    expect(
      await screen.findByLabelText("Backend-specific options (JSON)"),
    ).toHaveValue("not json at all");
    expect(screen.getByRole("alert")).toHaveTextContent(/JSON/i);
    expect(mockedPut).not.toHaveBeenCalled();
  });

  it("refuses a gateway reachability with no reachability object and blocks the save", async () => {
    await openEdit();
    // Switch the row to gateway reachability with the pane emptied: the
    // gateway object has nowhere to come from.
    const pane = await openPane();
    fireEvent.change(pane, { target: { value: "{}" } });
    await userEvent.click(reachabilitySelect());
    await userEvent.click(
      await screen.findByRole("option", { name: /gateway_httproute/ }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    expect(
      await screen.findByText(/set it in the advanced options/i),
    ).toBeInTheDocument();
    expect(mockedPut).not.toHaveBeenCalled();
  });
});

describe("Kubernetes port_forward needs a kubeconfig", () => {
  it("blocks the save and says why when the connection leaves kubeconfig", async () => {
    await openCreateK8s();
    await userEvent.type(
      screen.getByLabelText("Kubeconfig path"),
      "/home/op/.kube/config",
    );
    await userEvent.type(screen.getByLabelText("Namespace"), "workspaces");
    await userEvent.click(reachabilitySelect());
    await userEvent.click(
      await screen.findByRole("option", { name: /port_forward/ }),
    );
    // Now move the connection away from kubeconfig while port_forward is
    // chosen: the choice stays, but the save is blocked with the reason.
    await userEvent.click(screen.getByRole("combobox", { name: "Connection" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "in_cluster" }),
    );

    expect(
      await screen.findByText(/port_forward reachability needs a kubeconfig/),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    expect(mockedPost).not.toHaveBeenCalled();
  });

  it("lets the save through once the connection is back to kubeconfig", async () => {
    await openCreateK8s();
    await userEvent.type(
      screen.getByLabelText("Kubeconfig path"),
      "/home/op/.kube/config",
    );
    await userEvent.type(screen.getByLabelText("Namespace"), "workspaces");
    await userEvent.click(reachabilitySelect());
    await userEvent.click(
      await screen.findByRole("option", { name: /port_forward/ }),
    );
    await userEvent.click(screen.getByRole("combobox", { name: "Connection" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "in_cluster" }),
    );
    await userEvent.click(screen.getByRole("combobox", { name: "Connection" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "kubeconfig" }),
    );

    expect(
      screen.queryByText(/port_forward reachability needs a kubeconfig/),
    ).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    await waitFor(() => expect(mockedPost).toHaveBeenCalled());
  });
});

describe("Kubernetes provider stored values", () => {
  async function saveUnchanged(): Promise<unknown> {
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );
    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    const body = mockedPut.mock.calls[0]?.[1] as { config: unknown };
    return body.config;
  }

  it("sends a service account connection back whole, the masked token included", async () => {
    const config = {
      ...K8S_ROW.config,
      connection: {
        kind: "service_account_token",
        apiserver_url: "https://apiserver.example.test:6443",
        ca_data:
          "-----BEGIN CERTIFICATE-----\nmade-up\n-----END CERTIFICATE-----\n",
        token: "**********",
        namespace: "workspaces",
      },
    };
    await openEdit({ ...K8S_ROW, config });

    expect(await saveUnchanged()).toEqual(config);
  });

  it("offers agent_sandbox disabled, as not built yet", async () => {
    await openCreateK8s();
    await userEvent.click(screen.getByRole("combobox", { name: "Variant" }));

    const option = await screen.findByRole("option", { name: /agent_sandbox/ });
    expect(option).toHaveAttribute("aria-disabled", "true");
    expect(option).toHaveTextContent("Not built yet.");
  });

  it("keeps a stored agent_sandbox selected and sends it back", async () => {
    const config = { ...K8S_ROW.config, variant: "agent_sandbox" };
    await openEdit({ ...K8S_ROW, config });
    await userEvent.click(
      await screen.findByRole("combobox", { name: "Variant" }),
    );
    expect(
      await screen.findByRole("option", { name: /agent_sandbox/ }),
    ).not.toHaveAttribute("aria-disabled", "true");
    await userEvent.keyboard("{Escape}");

    expect(await saveUnchanged()).toEqual(config);
  });

  it("says what default deny egress does and where the kubeconfig path is", async () => {
    await openCreateK8s();

    expect(
      screen.getByRole("switch", { name: "Default deny egress" }),
    ).toHaveAccessibleDescription(
      "Cuts the workspace pods off from everything outbound, DNS included, until rules allow it.",
    );
    expect(
      screen.getByLabelText("Kubeconfig path"),
    ).toHaveAccessibleDescription(
      "A path on the computer primer runs on. ~ is that user's home folder.",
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
