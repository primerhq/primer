import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { useToastStore } from "@/components/ui";
import type { ArtifactInfo } from "@/api/types";
import { PublicCards } from "./PublicCard";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

const asking = (over: Partial<ArtifactInfo> = {}): ArtifactInfo => ({
  id: "page-1",
  title: "Weekly sales",
  description: "",
  slug: "weekly-sales",
  visibility: "restricted",
  may: "owner",
  created_at: "2026-05-31T09:00:00Z",
  updated_at: "2026-05-31T09:00:00Z",
  preview_url: "/a/_draft/page-1",
  asks_public: { at: "2026-05-31T09:00:00Z" },
  ...over,
});

function show(...items: ArtifactInfo[]) {
  vi.mocked(apiGet).mockResolvedValue({ items, next_cursor: null });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PublicCards sid="sess-1" />
    </QueryClientProvider>,
  );
}

const messages = () =>
  useToastStore.getState().toasts.map((toast) => toast.message);

/** The yes, once it takes a click: it comes up by itself, so it waits a moment. */
async function ready() {
  const yes = await screen.findByRole("button", { name: "Make it public" });
  await waitFor(() => expect(yes).not.toHaveAttribute("aria-disabled"));
  return yes;
}

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiPost).mockReset().mockResolvedValue({});
  useToastStore.setState({ toasts: [] });
});

describe("PublicCards", () => {
  it("shows the pages this session asked for, to their owner only", async () => {
    show(
      asking(),
      asking({ id: "page-2", title: "Not mine", may: "full" }),
      asking({ id: "page-3", title: "Answered", asks_public: null }),
    );

    const card = await screen.findByTestId("public-card");
    expect(card).toHaveTextContent("Make this page public?");
    expect(screen.getByText("Weekly sales")).toBeInTheDocument();
    expect(card).toHaveTextContent("New versions are public at once");
    expect(card).toHaveTextContent(`${window.location.origin}/a/weekly-sales`);
    expect(card).toHaveTextContent("Nothing is published yet.");
    expect(
      screen.getByRole("link", { name: "Look at the page first" }),
    ).toHaveAttribute("href", "/a/_draft/page-1");
    expect(apiGet).toHaveBeenCalledWith(
      "/artifacts?asked_in=sess-1",
      expect.anything(),
    );
  });

  it.each([
    ["Make it public", "confirm", ["The page is public now"]],
    ["Keep it as it is", "refuse", []],
  ])("%s sends %s and the card goes", async (button, decision, said) => {
    show(asking({ live: 1, url: "/a/weekly-sales" }));
    await ready();
    vi.mocked(apiGet).mockResolvedValue({ items: [], next_cursor: null });

    await userEvent.click(screen.getByRole("button", { name: button }));

    expect(apiPost).toHaveBeenCalledWith("/artifacts/page-1/public", {
      decision,
    });
    await waitFor(() =>
      expect(screen.queryByTestId("public-card")).not.toBeInTheDocument(),
    );
    expect(messages()).toEqual(said);
  });

  it("takes no yes in the moment it comes up", async () => {
    show(asking());
    const yes = await screen.findByRole("button", { name: "Make it public" });

    await userEvent.click(yes);

    expect(apiPost).not.toHaveBeenCalled();
  });

  it("asks anew when the page asks again after a no", async () => {
    show(asking());
    await ready();
    vi.mocked(apiGet).mockResolvedValue({
      items: [asking({ asks_public: { at: "2026-05-31T09:05:00Z" } })],
      next_cursor: null,
    });

    await userEvent.click(
      screen.getByRole("button", { name: "Keep it as it is" }),
    );
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2));

    await userEvent.click(await ready());
    expect(apiPost).toHaveBeenLastCalledWith("/artifacts/page-1/public", {
      decision: "confirm",
    });
  });

  it("goes when somebody else has answered", async () => {
    show(asking());
    await ready();
    vi.mocked(apiPost).mockRejectedValue(
      new ApiError({ status: 409, title: "Conflict" }),
    );
    vi.mocked(apiGet).mockResolvedValue({ items: [], next_cursor: null });

    await userEvent.click(
      screen.getByRole("button", { name: "Make it public" }),
    );

    await waitFor(() =>
      expect(screen.queryByTestId("public-card")).not.toBeInTheDocument(),
    );
    expect(messages()).toEqual(["Already answered"]);
  });

  it("can be answered again when saving failed", async () => {
    show(asking());
    vi.mocked(apiPost).mockRejectedValueOnce(
      new ApiError({ status: 500, title: "Oops" }),
    );
    const yes = await ready();

    await userEvent.click(yes);
    await waitFor(() =>
      expect(messages()).toEqual(["Could not save your answer"]),
    );
    await userEvent.click(yes);

    expect(apiPost).toHaveBeenCalledTimes(2);
  });
});
