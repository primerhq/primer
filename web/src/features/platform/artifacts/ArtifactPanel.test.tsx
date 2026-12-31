import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, apiDelete, apiGet, apiPatch, apiPost } from "@/api/client";
import type { ArtifactInfo } from "@/api/types";
import { ArtifactPanel } from "./ArtifactPanel";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
    apiPatch: vi.fn(),
    apiDelete: vi.fn(),
  };
});

vi.mock("./VersionList", () => ({
  VersionList: () => <p>versions</p>,
}));

vi.mock("./AccessForm", () => ({
  AccessForm: () => <p>access</p>,
}));

const PUBLISHED_AT = "2026-05-31T10:00:00Z";

const page = (over: Partial<ArtifactInfo> = {}): ArtifactInfo => ({
  id: "page-1",
  title: "Weekly sales",
  description: "",
  slug: "weekly-sales",
  visibility: "restricted",
  may: "owner",
  url: "/a/weekly-sales",
  live: 1,
  created_at: "2026-05-31T09:00:00Z",
  updated_at: "2026-05-31T09:00:00Z",
  preview_url: "/a/_draft/page-1",
  draft: {
    entry: "index.html",
    files: 1,
    size: 10,
    needs: [],
    taken_at: "2026-05-31T09:00:00Z",
  },
  versions: [1],
  asks_public: null,
  ...over,
});

function show(given: ArtifactInfo) {
  vi.mocked(apiGet).mockImplementation(async (asked: string) => {
    if (asked.endsWith("/versions"))
      return [
        {
          number: 1,
          live: true,
          entry: "index.html",
          files: 1,
          size: 10,
          needs: [],
          published_by: null,
          published_at: PUBLISHED_AT,
        },
      ];
    if (asked === "/artifacts/page-1") return given;
    throw new Error(`unexpected path: ${asked}`);
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter initialEntries={["/platform/artifacts/page-1"]}>
        <ArtifactPanel id="page-1" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiPost).mockReset().mockResolvedValue({});
  vi.mocked(apiPatch).mockReset().mockResolvedValue({});
  vi.mocked(apiDelete).mockReset().mockResolvedValue({});
});

describe("ArtifactPanel", () => {
  it("shows where a live artifact opens, and nothing new to publish", async () => {
    show(page());

    const open = await screen.findByRole("link", { name: "Open" });
    expect(open).toHaveAttribute("href", "/a/weekly-sales");
    expect(
      screen.getByRole("button", { name: "Take offline" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
    expect(screen.getByText("versions")).toBeInTheDocument();
    expect(screen.getByText("access")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Publish the draft" }),
    ).not.toBeInTheDocument();
  });

  it("offers to publish when the draft is newer than the last version", async () => {
    show(
      page({
        draft: {
          entry: "index.html",
          files: 1,
          size: 10,
          needs: [],
          taken_at: "2026-05-31T11:00:00Z",
        },
      }),
    );

    await userEvent.click(
      await screen.findByRole("button", { name: "Publish the draft" }),
    );

    expect(apiPost).toHaveBeenCalledWith("/artifacts/page-1/publish");
  });

  it("shows a reader only where to open it", async () => {
    show(
      page({
        may: "read",
        draft: null,
        versions: null,
        preview_url: null,
      }),
    );

    expect(await screen.findByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      "/a/weekly-sales",
    );
    expect(
      screen.queryByRole("button", { name: "Publish the draft" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Edit details" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Take offline" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Delete" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("versions")).not.toBeInTheDocument();
    expect(screen.queryByText("access")).not.toBeInTheDocument();
  });

  it("deletes only after asking", async () => {
    show(page());

    await userEvent.click(
      await screen.findByRole("button", { name: "Delete" }),
    );
    expect(apiDelete).not.toHaveBeenCalled();
    await userEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Delete",
      }),
    );

    expect(apiDelete).toHaveBeenCalledWith("/artifacts/page-1");
  });

  it("takes it offline only after asking", async () => {
    show(page());

    await userEvent.click(
      await screen.findByRole("button", { name: "Take offline" }),
    );
    expect(apiPost).not.toHaveBeenCalled();
    await userEvent.click(
      await screen.findByRole("button", { name: "Take it offline" }),
    );

    expect(apiPost).toHaveBeenCalledWith("/artifacts/page-1/unpublish");
  });

  it("saves only the details that changed", async () => {
    show(
      page({
        versions: [],
        live: null,
        url: null,
        preview_url: null,
      }),
    );

    await userEvent.click(
      await screen.findByRole("button", { name: "Edit details" }),
    );
    await userEvent.clear(await screen.findByLabelText("Title"));
    await userEvent.type(screen.getByLabelText("Title"), "May");
    await userEvent.clear(screen.getByLabelText("Address"));
    await userEvent.type(screen.getByLabelText("Address"), "may");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(apiPatch).toHaveBeenCalledWith("/artifacts/page-1", {
      title: "May",
      slug: "may",
    });
  });

  it("keeps the address of a page that was published once", async () => {
    show(page());

    await userEvent.click(
      await screen.findByRole("button", { name: "Edit details" }),
    );

    expect(await screen.findByLabelText("Title")).toBeInTheDocument();
    expect(screen.queryByLabelText("Address")).not.toBeInTheDocument();
  });

  it("keeps what is typed when reading it again fails", async () => {
    show(page());
    await userEvent.click(
      await screen.findByRole("button", { name: "Edit details" }),
    );
    await userEvent.type(screen.getByLabelText("Description"), "By region");
    vi.mocked(apiGet).mockRejectedValue(
      new ApiError({ status: 503, title: "Starting" }),
    );

    fireEvent(window, new Event("visibilitychange"));

    expect(
      await screen.findByText("Couldn't read this artifact again"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Description")).toHaveValue("By region");
    // The versions are still known: this draft was published.
    expect(screen.queryByText("Publish the draft")).not.toBeInTheDocument();
  });

  it("offers to publish the first draft", async () => {
    show(page({ versions: [], live: null, url: null }));

    expect(
      await screen.findByRole("button", { name: "Publish the draft" }),
    ).toBeInTheDocument();
  });

  it("shows the asking card to its owner", async () => {
    show(
      page({
        asks_public: { at: "2026-05-31T09:00:00Z" },
        url: null,
        live: null,
      }),
    );

    expect(
      await screen.findByRole("region", { name: "Make this page public?" }),
    ).toBeInTheDocument();
  });
});
