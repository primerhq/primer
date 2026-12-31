import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { apiGet, apiPost } from "@/api/client";
import type { ArtifactInfo } from "@/api/types";
import { VersionList } from "./VersionList";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

type VersionLike = {
  number: number;
  live: boolean;
  entry: string;
  files: number;
  size: number;
  needs: Array<{ kind: "agent"; id: string }>;
  published_by: string | null;
  published_at: string;
};

const page = (): ArtifactInfo => ({
  id: "page-1",
  title: "Weekly sales",
  description: "",
  slug: "weekly-sales",
  visibility: "restricted",
  may: "owner",
  created_at: "2026-05-31T09:00:00Z",
  updated_at: "2026-05-31T09:00:00Z",
  preview_url: "/a/_draft/page-1",
  asks_public: null,
});

const version = (over: Partial<VersionLike> = {}): VersionLike => ({
  number: 1,
  live: false,
  entry: "index.html",
  files: 12,
  size: 3400000,
  needs: [],
  published_by: null,
  published_at: "2026-05-31T09:00:00Z",
  ...over,
});

const ANN = [{ id: "user-1", username: "ann" }];

function show(
  versions: VersionLike[] | Error,
  names: typeof ANN | Error = ANN,
) {
  vi.mocked(apiGet).mockImplementation(async (path) => {
    const answer = path.startsWith("/artifacts/")
      ? versions
      : path.startsWith("/users/lookup")
        ? names
        : null;
    if (answer instanceof Error) throw answer;
    if (answer != null) return answer;
    throw new Error(`unexpected path: ${path}`);
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <VersionList page={page()} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiPost).mockReset().mockResolvedValue({});
});

describe("VersionList", () => {
  it("shows two versions, marks the live one, and names its publisher", async () => {
    show([
      version({
        number: 3,
        live: true,
        published_by: "user-1",
        needs: [{ kind: "agent", id: "sales" }],
      }),
      version({ number: 2 }),
    ]);

    const list = await screen.findByRole("list", { name: "Versions" });
    expect(list).toHaveTextContent("Version 3");
    expect(list).toHaveTextContent("People see this one");
    await waitFor(() => expect(list).toHaveTextContent("ann, "));
    expect(list).toHaveTextContent("Run the agent");
    expect(
      screen.getByRole("button", { name: "Show version 2" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Show version 3" }),
    ).not.toBeInTheDocument();
  });

  it("calls a publisher deleted only when the names are known", async () => {
    show([version({ published_by: "user-2" })]);
    expect(await screen.findByText(/A deleted account/)).toBeInTheDocument();
  });

  it("names nobody when the names cannot be read", async () => {
    show([version({ published_by: "user-1" })], new Error("gone"));

    const list = await screen.findByRole("list", { name: "Versions" });
    await waitFor(() =>
      expect(apiGet).toHaveBeenCalledWith(
        expect.stringMatching(/^\/users\/lookup/),
        expect.anything(),
      ),
    );
    expect(list).not.toHaveTextContent("A deleted account");
  });

  it("posts the chosen number when a version is shown", async () => {
    show([version({ number: 3, live: true }), version({ number: 2 })]);

    await userEvent.click(
      await screen.findByRole("button", { name: "Show version 2" }),
    );

    expect(apiPost).toHaveBeenCalledWith("/artifacts/page-1/activate", {
      number: 2,
    });
  });

  it("says so when nothing was published yet", async () => {
    show([]);
    expect(
      await screen.findByText("Nothing was published yet."),
    ).toBeInTheDocument();
  });

  it("keeps the versions when reading them again fails", async () => {
    show([version({ number: 3, live: true })]);
    const list = await screen.findByRole("list", { name: "Versions" });
    vi.mocked(apiGet).mockClear().mockRejectedValue(new Error("gone"));

    fireEvent(window, new Event("visibilitychange"));

    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(list).toBeInTheDocument();
    expect(
      screen.queryByText("Couldn't load the versions"),
    ).not.toBeInTheDocument();
  });

  it("shows the refusal when the versions cannot be read", async () => {
    show(new Error("the network went away"));
    expect(
      await screen.findByText("Couldn't load the versions"),
    ).toBeInTheDocument();
  });
});
