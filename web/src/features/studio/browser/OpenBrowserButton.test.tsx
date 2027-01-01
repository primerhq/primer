import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { drawn } from "@/test/drawn";
import { OpenBrowserButton } from "./OpenBrowserButton";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);

// Where the address ends up, read from inside the router.
function LocationProbe() {
  const { pathname, search } = useLocation();
  return <p data-testid="address">{`${pathname}${search}`}</p>;
}

function show(sid: string, enabled: boolean, path = "/studio?tab=notes") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <LocationProbe />
        <OpenBrowserButton sid={sid} enabled={enabled} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

beforeEach(() => {
  mockedGet.mockReset();
});

describe("OpenBrowserButton", () => {
  it("stays hidden while no browser runs", async () => {
    mockedGet.mockResolvedValue({ running: false, may_control: false });
    const client = show("sess-1", true);
    await drawn(client, queryKeys.browser("sess-1"));
    expect(screen.queryByTestId("open-browser")).toBeNull();
  });

  it("reads nothing at all when disabled", async () => {
    show("sess-1", false);
    // Flush the pending microtasks: a query would have asked by now.
    await Promise.resolve();
    expect(mockedGet).not.toHaveBeenCalled();
    expect(screen.queryByTestId("open-browser")).toBeNull();
  });

  it("appears once a browser runs", async () => {
    mockedGet.mockResolvedValue({ running: true, may_control: true });
    show("sess-1", true);
    expect(await screen.findByTestId("open-browser")).toBeInTheDocument();
  });

  it("a click puts browser=<sid> into the address and keeps the other parameters", async () => {
    mockedGet.mockResolvedValue({ running: true, may_control: true });
    show("sess-1", true, "/studio?tab=notes");
    await userEvent.click(await screen.findByTestId("open-browser"));
    await waitFor(() =>
      expect(screen.getByTestId("address")).toHaveTextContent(
        "/studio?tab=notes&browser=sess-1",
      ),
    );
  });
});
