import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { InternalCollectionsPage } from "./InternalCollectionsPage";
import { apiGet, ApiError } from "@/api/client";
import { useToastStore } from "@/components/ui";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/system/internal-collections"]}>
        <Routes>
          <Route
            path="/system/internal-collections"
            element={<InternalCollectionsPage />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  useToastStore.setState({ toasts: [] });
  // The config probe answers 404: the subsystem is simply not configured.
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/internal_collections/config")) {
      throw new ApiError({
        status: 404,
        title: "Not Found",
        extensions: { message: "no config row" },
      });
    }
    return { items: [], total: 0 };
  });
});

describe("InternalCollectionsPage", () => {
  it("renders a calm Not-configured state on HTTP 404", async () => {
    renderPage();
    expect(await screen.findByTestId("not-configured")).toBeInTheDocument();
    expect(screen.getByText("Not configured")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^configure$/i }),
    ).toBeInTheDocument();
  });

  it("emits ZERO error toasts on the 404 path", async () => {
    renderPage();
    await screen.findByTestId("not-configured");
    // Give any stray async toast a chance to appear, then confirm none did.
    expect(useToastStore.getState().toasts).toHaveLength(0);
  });

  it("renders ZERO danger banners on the 404 path", async () => {
    renderPage();
    await screen.findByTestId("not-configured");
    expect(screen.queryByText(/couldn't load/i)).toBeNull();
    expect(screen.queryAllByRole("alert")).toHaveLength(0);
  });
});
