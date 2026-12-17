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
