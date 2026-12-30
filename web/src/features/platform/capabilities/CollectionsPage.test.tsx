import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { CollectionsPage } from "./CollectionsPage";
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

function renderAt(path: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/platform/collections/*" element={<CollectionsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.unstubAllGlobals());

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockImplementation(async (path: string) => {
    if (path.includes("/documents?path=")) {
      return { document: { title: "A" }, content: "# Hello" };
    }
    if (path.includes("/documents")) {
      return {
        documents: [{ path: "a.md", document_id: "d1", size: 10 }],
        next_after_path: null,
      };
    }
    if (path.endsWith("/search")) {
      return { documents_total: 5, state: "disabled" };
    }
    if (/^\/collections\/[^/]+$/.test(path)) {
      return { id: "col-1", description: "Docs", system: false };
    }
    if (path.startsWith("/collections")) {
      return {
        items: [{ id: "col-1", description: "Docs", system: false }],
        total: 1,
      };
    }
    return { items: [], total: 0 };
  });
  mockedPost.mockResolvedValue({ hits: [] });
  mockedPut.mockResolvedValue({});
  mockedDelete.mockResolvedValue(undefined);
});

describe("CollectionsPage list", () => {
  it("renders the collection list with a document count", async () => {
    renderAt("/platform/collections");
    expect(await screen.findByText("Docs")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByText(/documents/)).toBeInTheDocument(),
    );
  });

  it("opens the detail view when a collection is clicked", async () => {
    renderAt("/platform/collections");
    await userEvent.click(await screen.findByText("Docs"));
    // The detail view renders its tabs.
    expect(
      await screen.findByRole("tab", { name: "Documents" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Search" })).toBeInTheDocument();
  });
});

describe("CollectionsPage documents", () => {
  it("adds a document", async () => {
    renderAt("/platform/collections/col-1");
    await userEvent.click(
      await screen.findByRole("button", { name: /add document/i }),
    );
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText(/path/i), "notes/a.md");
    await userEvent.type(
      within(dialog).getByLabelText(/content/i),
      "Hello world",
    );
    await userEvent.click(
      within(dialog).getByRole("button", { name: /add document/i }),
    );
    await waitFor(() =>
      expect(mockedPut).toHaveBeenCalledWith(
        expect.stringContaining("/collections/col-1/documents?path="),
        expect.objectContaining({ content: "Hello world" }),
      ),
    );
  });

  it("deletes a document after confirmation", async () => {
    renderAt("/platform/collections/col-1");
    await userEvent.click(await screen.findByLabelText("Delete document a.md"));
    await userEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    await waitFor(() =>
      expect(mockedDelete).toHaveBeenCalledWith(
        expect.stringContaining("/collections/col-1/documents?path=a.md"),
      ),
    );
  });
});

describe("CollectionsPage document links", () => {
  it("opens the target of a link in the open document", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.includes("/documents?path=a.md")) {
        return { document: {}, content: "[next](reference/next#part)" };
      }
      if (path.includes("/documents?path=")) {
        return { document: {}, content: "Target content" };
      }
      if (path.includes("/documents")) {
        return {
          documents: [{ path: "a.md", document_id: "d1", size: 10 }],
          next_after_path: null,
        };
      }
      if (/^\/collections\/[^/]+$/.test(path)) {
        return { id: "col-1", description: "Docs", system: false };
      }
      return { items: [], total: 0 };
    });
    renderAt("/platform/collections/col-1");

    await userEvent.click(await screen.findByRole("button", { name: "next" }));

    expect(await screen.findByText("Target content")).toBeInTheDocument();
    expect(mockedGet).toHaveBeenCalledWith(
      "/collections/col-1/documents?path=reference%2Fnext",
      expect.anything(),
    );
  });
});

describe("CollectionsPage search", () => {
  it("runs a search query and shows ranked hits", async () => {
    mockedPost.mockImplementation(async (path: string) => {
      if (path.includes("/search")) {
        return {
          hits: [
            {
              document_id: "d1",
              path: "a.md",
              score: 0.92,
              text: "matching text",
            },
          ],
        };
      }
      return { items: [] };
    });
    renderAt("/platform/collections/col-1");
    await userEvent.click(await screen.findByRole("tab", { name: "Search" }));
    await userEvent.type(screen.getByLabelText("Search query"), "hello");
    await userEvent.click(screen.getByRole("button", { name: /^search$/i }));
    expect(await screen.findByText("matching text")).toBeInTheDocument();
    expect(screen.getByText("0.920")).toBeInTheDocument();
  });
});

describe("CollectionsPage document tree", () => {
  it("renders nested folder paths as a collapsible tree and opens files inline", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.includes("/documents?path=")) {
        if (path.includes("api")) {
          return { document: {}, content: "# API content" };
        }
        return { document: { title: "Intro" }, content: "# Intro content" };
      }
      if (path.includes("/documents")) {
        return {
          documents: [
            { path: "guides/intro.md", document_id: "d1", size: 20 },
            { path: "guides/api.md", document_id: "d2", size: 30 },
            { path: "readme.md", document_id: "d3", size: 15 },
          ],
          next_after_path: null,
        };
      }
      if (/^\/collections\/[^/]+$/.test(path)) {
        return { id: "col-1", description: "Docs", system: false };
      }
      return { items: [], total: 0 };
    });
    renderAt("/platform/collections/col-1");

    // The nested "guides" folder renders (expanded by default), with its
    // files and the root-level file all visible.
    expect(await screen.findByText("guides")).toBeInTheDocument();
    expect(screen.getByText("intro.md")).toBeInTheDocument();
    expect(screen.getByText("api.md")).toBeInTheDocument();
    expect(screen.getByText("readme.md")).toBeInTheDocument();

    // The first document auto-opens inline in the reader pane.
    expect(await screen.findByText("Intro content")).toBeInTheDocument();

    // Clicking another file opens it inline.
    await userEvent.click(screen.getByText("api.md"));
    expect(await screen.findByText("API content")).toBeInTheDocument();

    // The folder collapses when clicked, hiding its files.
    await userEvent.click(screen.getByText("guides"));
    expect(screen.queryByText("intro.md")).toBeNull();
    expect(screen.queryByText("api.md")).toBeNull();
  });
});

describe("CollectionsPage further documents", () => {
  it("loads the next page at the end of the list, but not while a filter is set", async () => {
    let reachEnd: (() => void) | null = null;
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(seen: (entries: { isIntersecting: boolean }[]) => void) {
          reachEnd = () => seen([{ isIntersecting: true }]);
        }
        observe() {}
        disconnect() {
          reachEnd = null;
        }
      },
    );
    const page = (name: string, next: string | null) => ({
      documents: [{ path: name, document_id: name, size: 1 }],
      next_after_path: next,
    });
    mockedGet.mockImplementation(async (path: string) => {
      if (path.includes("/documents?path=")) return { content: "text" };
      if (path.includes("after_path=a.md")) return page("b.md", "b.md");
      if (path.includes("after_path=b.md")) return page("c.md", null);
      if (path.includes("/documents")) return page("a.md", "a.md");
      return { id: "col-1", description: "Docs", system: false };
    });
    renderAt("/platform/collections/col-1");

    await waitFor(() => expect(reachEnd).not.toBeNull());
    act(() => reachEnd?.());
    expect(await screen.findByText("b.md")).toBeInTheDocument();

    await userEvent.type(screen.getByLabelText("Filter files"), "b");
    expect(reachEnd).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show more" }));
    await userEvent.clear(screen.getByLabelText("Filter files"));
    expect(await screen.findByText("c.md")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });
});
