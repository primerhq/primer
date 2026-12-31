import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, apiGet, apiPut } from "@/api/client";
import { useToastStore } from "@/components/ui";
import type { components } from "@/api/schema";
import { TrustedSitesPage } from "./TrustedSitesPage";

type Sites = components["schemas"]["ArtifactSites"];

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPut: vi.fn() };
});

const stored = (over: Partial<Sites> = {}): Sites => ({
  id: "sites-1",
  scripts: [],
  styles: [],
  images: [],
  fonts: [],
  data: [],
  ...over,
});

function show(answer: Sites) {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/artifact_sites") return answer;
    throw new ApiError({ status: 404, title: "Not found" });
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <TrustedSitesPage />
    </QueryClientProvider>,
  );
}

const messages = () =>
  useToastStore.getState().toasts.map((toast) => toast.message);

const dataField = () => screen.getByLabelText("Data");

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiPut).mockReset();
  useToastStore.setState({ toasts: [] });
});

describe("TrustedSitesPage", () => {
  it("shows the stored sites one per line", async () => {
    show(stored({ data: ["https://a.example.com", "https://b.example.com"] }));

    await waitFor(() => expect(dataField()).toBeInTheDocument());
    expect(dataField()).toHaveValue(
      "https://a.example.com\nhttps://b.example.com",
    );
  });

  it("saves all five lists, tidied", async () => {
    const answer = stored({ data: ["https://api.example.com"] });
    vi.mocked(apiPut).mockResolvedValue(answer);
    show(stored());

    await waitFor(() => expect(dataField()).toBeInTheDocument());
    fireEvent.change(dataField(), {
      target: { value: " HTTPS://Api.Example.com/ " },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(messages()).toEqual([
        "Saved. Pages use it the next time they are opened.",
      ]),
    );
    expect(apiPut).toHaveBeenCalledWith("/artifact_sites", {
      scripts: [],
      styles: [],
      images: [],
      fonts: [],
      data: ["https://api.example.com"],
    });
  });

  it.each(["http://api.example.com", "https://api.example.com/path"])(
    "refuses %s and puts nothing",
    async (line) => {
      show(stored());

      await waitFor(() => expect(dataField()).toBeInTheDocument());
      fireEvent.change(dataField(), { target: { value: line } });
      await userEvent.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() =>
        expect(
          screen.getByText(
            `${line} is not a whole site such as https://example.com`,
          ),
        ).toBeInTheDocument(),
      );
      expect(apiPut).not.toHaveBeenCalled();
    },
  );

  it("shows the refusal when the load failed", async () => {
    vi.mocked(apiGet).mockImplementation(async (path: string) => {
      if (path === "/artifact_sites") {
        throw new ApiError({
          status: 500,
          title: "Server error",
          detail: "No sites for you",
        });
      }
      throw new ApiError({ status: 404, title: "Not found" });
    });
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <TrustedSitesPage />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText("Couldn't load the trusted sites"),
    ).toBeInTheDocument();
  });
});
