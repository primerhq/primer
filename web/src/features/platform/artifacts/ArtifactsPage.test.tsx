import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, apiGet } from "@/api/client";
import type { ArtifactInfo } from "@/api/types";
import { ArtifactsPage } from "./ArtifactsPage";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

vi.mock("./ArtifactPanel", () => ({
  ArtifactPanel: ({ id }: { id: string }) => <p>panel of {id}</p>,
}));

const artifact = (over: Partial<ArtifactInfo> = {}): ArtifactInfo => ({
  id: "page-1",
  title: "Weekly sales",
  description: "",
  slug: "weekly-sales",
  visibility: "restricted",
  may: "owner",
  live: 1,
  created_at: "2026-05-31T09:00:00Z",
  updated_at: "2026-05-31T09:00:00Z",
  ...over,
});

function show(path: string, answer: (path: string) => unknown) {
  vi.mocked(apiGet).mockImplementation(async (asked: string) => answer(asked));
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/platform/artifacts/*" element={<ArtifactsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const items = (...rows: ArtifactInfo[]) => ({ items: rows, next_cursor: null });
const workspaces = {
  items: [{ id: "ws-1", name: "Sales team" }],
  total: 1,
};

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
});

describe("ArtifactsPage", () => {
  it("shows each artifact's title as a link, its slug and its state", async () => {
    show("/platform/artifacts", (path) =>
      path.startsWith("/artifacts")
        ? items(
            artifact(),
            artifact({
              id: "page-2",
              title: "Budget",
              slug: "budget",
              live: null,
            }),
            artifact({
              id: "page-3",
              title: "Notes",
              slug: "notes",
              asks_public: { at: "2026-05-31T09:00:00Z" },
            }),
          )
        : workspaces,
    );

    const link = await screen.findByRole("link", { name: "Weekly sales" });
    expect(link).toHaveAttribute("href", "/platform/artifacts/page-1");
    expect(screen.getByText("/a/weekly-sales")).toBeInTheDocument();
    expect(screen.getAllByText("Chosen people")).toHaveLength(3);
    expect(screen.getByText("Not published")).toBeInTheDocument();
    expect(screen.getByText("Waits for your yes")).toBeInTheDocument();
  });

  it("asks for the chosen workspace", async () => {
    show("/platform/artifacts?workspace=ws-1", (path) =>
      path.startsWith("/artifacts") ? items(artifact()) : workspaces,
    );

    await screen.findByRole("link", { name: "Weekly sales" });

    expect(apiGet).toHaveBeenCalledWith(
      "/artifacts?workspace_id=ws-1",
      expect.anything(),
    );
  });

  it("opens the artifact's panel", async () => {
    show("/platform/artifacts", (path) =>
      path.startsWith("/artifacts") ? items(artifact()) : workspaces,
    );

    await userEvent.click(
      await screen.findByRole("link", { name: "Weekly sales" }),
    );

    expect(await screen.findByText("panel of page-1")).toBeInTheDocument();
  });

  it("shows the empty state when there are none and a banner when the read fails", async () => {
    const { unmount } = show("/platform/artifacts", (path) =>
      path.startsWith("/artifacts") ? items() : workspaces,
    );
    expect(await screen.findByText("No artifacts yet")).toBeInTheDocument();
    unmount();

    show("/platform/artifacts", (path) => {
      if (path.startsWith("/artifacts")) {
        throw new ApiError({ status: 500, title: "Oops" });
      }
      return workspaces;
    });
    expect(
      await screen.findByText("Couldn't load the artifacts"),
    ).toBeInTheDocument();
  });
});
