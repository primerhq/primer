import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { WebSettingsPage } from "./WebSettingsPage";
import { apiGet, apiPut } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPut: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedPut = vi.mocked(apiPut);

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/platform/web"]}>
        <Routes>
          <Route path="/platform/web" element={<WebSettingsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/web_search_active_config")) {
      return { id: "ws", config: { mode: "single", provider_id: "p1" } };
    }
    if (path.startsWith("/web_fetch_active_config")) {
      return { id: "wf", config: { mode: "single", provider_id: "p1" } };
    }
    if (path.startsWith("/web_search_providers")) {
      return { items: [{ id: "p1", provider_type: "exa" }], total: 1 };
    }
    if (path.startsWith("/web_fetch_providers")) {
      return { items: [{ id: "p1", provider_type: "jina" }], total: 1 };
    }
    if (path.startsWith("/egress_policy")) {
      return { allow: ["10.0.0.0/8"], baseline: [] };
    }
    return { items: [], total: 0 };
  });
  mockedPut.mockResolvedValue({});
});

describe("WebSettingsPage", () => {
  it("does NOT auto-save on load (no silent writes)", async () => {
    renderPage();
    const textarea = await screen.findByLabelText(/egress allowlist/i);
    await waitFor(() => expect(textarea).toHaveValue("10.0.0.0/8"));
    // Loading the settings must never write.
    expect(mockedPut).not.toHaveBeenCalled();
  });

  it("detects dirty state and only writes on explicit Save", async () => {
    renderPage();
    const textarea = await screen.findByLabelText(/egress allowlist/i);
    await waitFor(() => expect(textarea).toHaveValue("10.0.0.0/8"));
    const section = textarea.closest("section") as HTMLElement;
    expect(section).not.toBeNull();

    // Clean: Save is disabled, no dirty badge.
    const saveButton = within(section).getByRole("button", {
      name: /^save$/i,
    });
    expect(saveButton).toBeDisabled();
    expect(within(section).queryByText(/unsaved changes/i)).toBeNull();

    // Edit: now dirty.
    await userEvent.type(textarea, "\n192.168.1.1");
    expect(within(section).getByText(/unsaved changes/i)).toBeInTheDocument();
    expect(saveButton).toBeEnabled();
    // Still no write until Save is pressed.
    expect(mockedPut).not.toHaveBeenCalled();

    await userEvent.click(saveButton);
    await waitFor(() => {
      expect(mockedPut).toHaveBeenCalledWith("/egress_policy", {
        allow: ["10.0.0.0/8", "192.168.1.1"],
      });
    });
  });

  it("Revert restores the loaded value and clears the dirty state", async () => {
    renderPage();
    const textarea = await screen.findByLabelText(/egress allowlist/i);
    await waitFor(() => expect(textarea).toHaveValue("10.0.0.0/8"));
    const section = textarea.closest("section") as HTMLElement;

    await userEvent.type(textarea, "\n1.2.3.4");
    const revertButton = within(section).getByRole("button", {
      name: /^revert$/i,
    });
    expect(revertButton).toBeEnabled();
    await userEvent.click(revertButton);
    await waitFor(() => expect(textarea).toHaveValue("10.0.0.0/8"));
    expect(within(section).queryByText(/unsaved changes/i)).toBeNull();
    expect(mockedPut).not.toHaveBeenCalled();
  });
});
