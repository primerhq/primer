import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, apiDelete, apiGet } from "@/api/client";
import { useToastStore } from "@/components/ui";
import type { components } from "@/api/schema";
import { AllowedPages } from "./AllowedPages";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiDelete: vi.fn() };
});

type AllowedPage = components["schemas"]["AllowedPage"];

const page = (over: Partial<AllowedPage> = {}): AllowedPage => ({
  artifact_id: "page-1",
  title: "Weekly sales",
  url: "/a/weekly-sales",
  items: [{ kind: "agent", id: "agent-1" }],
  given_at: "2026-05-31T09:00:00Z",
  ...over,
});

function show(...items: AllowedPage[]) {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/artifact_permissions") return items as AllowedPage[];
    throw new ApiError({ status: 404, title: "Not Found" });
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <AllowedPages />
    </QueryClientProvider>,
  );
}

const messages = () =>
  useToastStore.getState().toasts.map((toast) => toast.message);

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiDelete).mockReset().mockResolvedValue(undefined);
  useToastStore.setState({ toasts: [] });
});

describe("AllowedPages", () => {
  it("shows a page with its link, and what it may do", async () => {
    show(page());

    const list = await screen.findByRole("list", { name: "Pages you allowed" });
    expect(list).toHaveTextContent("Weekly sales");
    expect(list).toHaveTextContent("Run the agent");
    expect(screen.getByRole("link", { name: "Weekly sales" })).toHaveAttribute(
      "href",
      "/a/weekly-sales",
    );
  });

  it("shows a page without title as gone, and still has its button", async () => {
    show(page({ title: null, url: null }));

    const list = await screen.findByRole("list", { name: "Pages you allowed" });
    expect(list).toHaveTextContent("A page you can no longer open");
    expect(
      screen.getByRole("button", {
        name: "Take back what this page may do",
      }),
    ).toBeInTheDocument();
  });

  it("takes a page back when Take back is pressed, and the row goes", async () => {
    show(page());
    await screen.findByRole("list", { name: "Pages you allowed" });
    show();

    await userEvent.click(
      screen.getByRole("button", {
        name: "Take back what Weekly sales may do",
      }),
    );

    expect(apiDelete).toHaveBeenCalledWith("/artifact_permissions/page-1");
    await waitFor(() =>
      expect(
        screen.queryByRole("list", { name: "Pages you allowed" }),
      ).not.toBeInTheDocument(),
    );
    expect(messages()).toEqual(["Taken back"]);
  });

  it("says so when taking back is refused", async () => {
    show(page());
    await screen.findByRole("list", { name: "Pages you allowed" });
    vi.mocked(apiDelete).mockRejectedValue(
      new ApiError({ status: 500, title: "Oops" }),
    );

    await userEvent.click(
      screen.getByRole("button", {
        name: "Take back what Weekly sales may do",
      }),
    );

    await waitFor(() => expect(messages()).toEqual(["Oops"]));
  });

  it("shows the empty line when nothing is allowed", async () => {
    show();

    expect(
      await screen.findByText("You have not allowed any page to use primer."),
    ).toBeInTheDocument();
  });
});
