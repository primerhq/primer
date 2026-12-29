import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, apiDelete, apiGet, apiPost } from "@/api/client";
import type { AccessView } from "@/api/types";
import { useAuth } from "@/features/auth/useAuth";
import { FilesPage } from "./FilesPage";
import { startUploads } from "./uploads";
import type { StoredFile } from "./use-stored-files";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiDelete: vi.fn(),
}));

vi.mock("@/features/auth/useAuth");

vi.mock("./uploads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./uploads")>()),
  startUploads: vi.fn(),
}));

const mockApiGet = vi.mocked(apiGet);
const mockApiPost = vi.mocked(apiPost);
const mockApiDelete = vi.mocked(apiDelete);
const mockUseAuth = vi.mocked(useAuth);

type ObserverEntry = { isIntersecting: boolean };
type ObserverCallback = (entries: ObserverEntry[]) => void;

// The test decides when the end of the list is scrolled into view.
let observerCbs: ObserverCallback[] = [];

class IntersectionObserverStub {
  constructor(callback: ObserverCallback) {
    observerCbs.push(callback);
  }
  observe(): void {}
  disconnect(): void {}
}

function stored(path: string): StoredFile {
  return {
    path,
    size: 512,
    mime_type: "text/plain",
    sha256: "0".repeat(64),
    link: `/files/ws-1/${path}`,
    created_at: "2026-12-20T10:00:00Z",
    updated_at: "2026-12-20T10:00:00Z",
  };
}

function listing(
  folders: string[],
  files: string[],
  next_cursor: string | null = null,
) {
  return { folders, files: files.map(stored), next_cursor };
}

/** What the server says is in a folder; tests replace it. */
let answer: (url: string) => unknown;
/** The caller's level in the workspace, as the server words it. */
let level: AccessView["your_level"];

beforeEach(() => {
  vi.clearAllMocks();
  observerCbs = [];
  level = "read";
  answer = () => listing(["reports"], ["a.txt", "b.txt"]);
  mockApiPost.mockResolvedValue({ moved: 1 });
  mockApiDelete.mockResolvedValue({ deleted: 1 });
  mockUseAuth.mockReturnValue({
    isAdmin: true,
    auth: { principal: { id: "user-1" } },
  } as never);
  mockApiGet.mockImplementation(async (url: string) => {
    if (url === "/workspaces?limit=100") {
      return {
        items: [
          { id: "ws-1", name: "Research" },
          { id: "ws-2", name: "Books" },
        ],
        total: 2,
      };
    }
    if (url.endsWith("/access")) return { your_level: level };
    if (url.endsWith("/usage")) return { files: 3, bytes: 2048 };
    if (url.includes("/stored_files?under=")) return answer(url);
    throw new Error(`unexpected apiGet: ${url}`);
  });
  vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function Where() {
  return <span data-testid="where">{useLocation().pathname}</span>;
}

function renderFilesPage(initialEntry = "/platform/files") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route
            path="/platform/files/*"
            element={
              <>
                <FilesPage />
                <Where />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** The listing urls asked so far, in order. */
function listingCalls(): string[] {
  return mockApiGet.mock.calls
    .map(([url]) => String(url))
    .filter((url) => url.includes("/stored_files?under="));
}

describe("FilesPage", () => {
  it("goes to the first workspace when the address names none", async () => {
    renderFilesPage("/platform/files");
    await waitFor(() =>
      expect(screen.getByTestId("where")).toHaveTextContent(
        "/platform/files/ws-1",
      ),
    );
  });

  it("asks for the folder in the address, and links to the ones above it", async () => {
    renderFilesPage("/platform/files/ws-1/a%20b/may");
    await waitFor(() =>
      expect(listingCalls()).toEqual([
        "/workspaces/ws-1/stored_files?under=a%20b%2Fmay",
      ]),
    );
    expect(screen.getByRole("link", { name: "All files" })).toHaveAttribute(
      "href",
      "/platform/files/ws-1",
    );
    expect(screen.getByRole("link", { name: "a b" })).toHaveAttribute(
      "href",
      "/platform/files/ws-1/a%20b",
    );
    expect(screen.getByText("may")).toHaveAttribute("aria-current", "page");
  });

  it("reads a name with a written-out %2F as it is, not as a slash", async () => {
    renderFilesPage("/platform/files/ws-1/50%252Foff/a%20b");
    await waitFor(() =>
      expect(listingCalls()).toEqual([
        "/workspaces/ws-1/stored_files?under=50%252Foff%2Fa%20b",
      ]),
    );
  });

  it("says how much the workspace keeps", async () => {
    renderFilesPage("/platform/files/ws-1");
    expect(await screen.findByText("3 files, 2 KB")).toBeInTheDocument();
  });

  it.each([
    ["/platform/files/ws-1", "No stored files yet"],
    ["/platform/files/ws-1/reports", "Nothing in this folder"],
  ])("says so when nothing is at %s", async (address, words) => {
    answer = () => listing([], []);
    renderFilesPage(address);
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  it("says when the list could not be read, and Retry reads it again", async () => {
    answer = () => {
      throw new ApiError({ status: 500, title: "Broken" });
    };
    renderFilesPage("/platform/files/ws-1");
    expect(
      await screen.findByText("Couldn't load the files"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No stored files yet")).toBeNull();

    answer = () => listing([], ["a.txt"]);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("a.txt")).toBeInTheDocument();
    expect(screen.queryByText("Couldn't load the files")).toBeNull();
  });

  it("has no Upload button for somebody who may only read", async () => {
    mockUseAuth.mockReturnValue({
      isAdmin: false,
      auth: { principal: { id: "user-1" } },
    } as never);
    renderFilesPage("/platform/files/ws-1");
    expect(await screen.findByText("a.txt")).toBeInTheDocument();
    expect(mockApiGet).toHaveBeenCalledWith(
      "/workspaces/ws-1/access",
      expect.anything(),
    );
    await act(async () => {}); // the answer is in
    expect(screen.queryByRole("button", { name: "Upload" })).toBeNull();
  });

  it.each(["owner", "full"] as const)(
    "has the Upload button for somebody with %s access who is no admin",
    async (given) => {
      level = given;
      mockUseAuth.mockReturnValue({
        isAdmin: false,
        auth: { principal: { id: "user-1" } },
      } as never);
      renderFilesPage("/platform/files/ws-1");
      expect(
        await screen.findByRole("button", { name: "Upload" }),
      ).toBeInTheDocument();
    },
  );

  it("uploads into the open folder, and says which paths are taken", async () => {
    answer = () => listing([], ["reports/a.txt", "reports/b.txt"]);
    renderFilesPage("/platform/files/ws-1/reports");
    await screen.findByText("a.txt");

    const picked = new File(["hi"], "notes.md", { type: "text/markdown" });
    await userEvent.upload(screen.getByLabelText("Files to upload"), picked);

    expect(startUploads).toHaveBeenCalledWith(
      "ws-1",
      "reports",
      [picked],
      new Set(["reports/a.txt", "reports/b.txt"]),
    );
  });

  async function moveTo(path: string) {
    renderFilesPage("/platform/files/ws-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "Actions for a.txt" }),
    );
    await userEvent.click(
      await screen.findByRole("menuitem", { name: "Rename or move" }),
    );
    const input = await screen.findByLabelText("New path");
    await userEvent.clear(input);
    await userEvent.type(input, path);
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
  }

  it("moves a file, then reads the list again", async () => {
    await moveTo("old/a.txt");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mockApiPost).toHaveBeenCalledWith(
      "/workspaces/ws-1/stored_files/move",
      { src: "a.txt", dst: "old/a.txt" },
    );
    await waitFor(() => expect(listingCalls()).toHaveLength(2));
  });

  it("keeps the dialog open and says why when a move is refused", async () => {
    mockApiPost.mockRejectedValue(
      new ApiError({
        status: 409,
        title: "Conflict",
        detail: "That path is taken.",
      }),
    );
    await moveTo("b.txt");
    expect(await screen.findByText("That path is taken.")).toBeInTheDocument();
    expect(screen.getByLabelText("New path")).toHaveValue("b.txt");
    // Part of a folder can be moved when the rest is refused.
    await waitFor(() => expect(listingCalls()).toHaveLength(2));
  });

  it("asks before it deletes a folder with everything in it", async () => {
    renderFilesPage("/platform/files/ws-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "Actions for reports" }),
    );
    await userEvent.click(
      await screen.findByRole("menuitem", { name: "Delete" }),
    );
    expect(await screen.findByText("Delete reports?")).toBeInTheDocument();
    expect(mockApiDelete).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(mockApiDelete).toHaveBeenCalledWith(
        "/workspaces/ws-1/stored_files?path=reports&recursive=true",
      ),
    );
  });

  it("stays open until the server has answered, so a refusal is seen", async () => {
    let refuse: (err: unknown) => void = () => {};
    mockApiDelete.mockReturnValue(
      new Promise((_, reject) => {
        refuse = reject;
      }),
    );
    renderFilesPage("/platform/files/ws-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "Actions for reports" }),
    );
    await userEvent.click(
      await screen.findByRole("menuitem", { name: "Delete" }),
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Delete" }),
    );
    await userEvent.keyboard("{Escape}");
    expect(screen.getByText("Delete reports?")).toBeInTheDocument();

    refuse(
      new ApiError({
        status: 500,
        title: "Server error",
        detail: "The store is away.",
      }),
    );

    expect(await screen.findByText("The store is away.")).toBeInTheDocument();
    await waitFor(() => expect(listingCalls()).toHaveLength(2));
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("asks for no page while the list is read again: that would cut it short", async () => {
    answer = () => listing([], ["a.txt", "b.txt"], "cur-2");
    renderFilesPage("/platform/files/ws-1");
    await screen.findByText("a.txt");
    const before = observerCbs.length;
    // The list is asked for again after the deletion, and the answer takes its time.
    let arrive: (page: unknown) => void = () => {};
    answer = () =>
      new Promise((resolve) => {
        arrive = resolve;
      });
    await userEvent.click(
      screen.getByRole("button", { name: "Actions for a.txt" }),
    );
    await userEvent.click(
      await screen.findByRole("menuitem", { name: "Delete" }),
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Delete" }),
    );
    await waitFor(() => expect(listingCalls()).toHaveLength(2));
    expect(observerCbs).toHaveLength(before);

    act(() => arrive(listing([], ["b.txt"], "cur-2")));
    await waitFor(() => expect(screen.queryByText("a.txt")).toBeNull());
    // Now the end of the list is watched again.
    await waitFor(() => expect(observerCbs.length).toBeGreaterThan(before));
  });

  it("reads the next page when the end of the list comes into view", async () => {
    answer = (url) =>
      url.includes("cursor=cur-2")
        ? listing([], ["b.txt"])
        : listing([], ["a.txt"], "cur-2");
    renderFilesPage("/platform/files/ws-1");
    await screen.findByText("a.txt");

    act(() => observerCbs.at(-1)?.([{ isIntersecting: true }]));

    expect(await screen.findByText("b.txt")).toBeInTheDocument();
    expect(screen.getByText("a.txt")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("stops asking by itself after a page failed", async () => {
    answer = (url) => {
      if (url.includes("cursor=")) {
        throw new ApiError({ status: 500, title: "Broken" });
      }
      return listing([], ["a.txt"], "cur-2");
    };
    renderFilesPage("/platform/files/ws-1");
    await screen.findByText("a.txt");
    const before = observerCbs.length;

    act(() => observerCbs.at(-1)?.([{ isIntersecting: true }]));

    expect(
      await screen.findByText("Couldn't load the files"),
    ).toBeInTheDocument();
    expect(screen.getByText("a.txt")).toBeInTheDocument();
    expect(observerCbs).toHaveLength(before);
    expect(
      screen.getByRole("button", { name: "Show more" }),
    ).toBeInTheDocument();
  });
});
