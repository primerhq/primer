import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ApiError, apiDelete, apiGet } from "@/api/client";
import { queryClient } from "@/api/query-client";
import { formatFullDate } from "@/lib/format-date";
import { usePreferences } from "@/stores/preferences";
import { StudioLayout } from "./StudioLayout";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiDelete: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedDelete = vi.mocked(apiDelete);

const LISTING = "/workspaces/ws-1/files?path=.";

function offline(lastSeen: string | null): ApiError {
  return new ApiError({
    status: 503,
    type: "/errors/machine-offline",
    title: "Machine Offline",
    detail: "machine 'office-pc' is offline",
    extensions: { machine_name: "office-pc", last_seen_at: lastSeen },
  });
}

const UNREACHABLE = new ApiError({
  status: 503,
  type: "/errors/workspace-unreachable",
  title: "Workspace Unreachable",
});

const WORKSPACES = "/workspaces?limit=100";
const ROW = "/workspaces/ws-1";
const CHOICES = "/workspace_providers/_choices";
const WORKSPACE = { id: "ws-1", provider_id: "prov-1" };

// ws-1 runs on a provider of `kind`; its files answer whatever `listing` says
// and everything else is empty. `over` replaces the answer for one path.
function serve(
  listing: () => unknown,
  kind = "remote",
  over: Record<string, () => unknown> = {},
) {
  const answers: Record<string, () => unknown> = {
    [LISTING]: listing,
    [WORKSPACES]: () => ({ items: [WORKSPACE], total: 1 }),
    [ROW]: () => WORKSPACE,
    [CHOICES]: () => ({ items: [{ id: "prov-1", kind, label: kind }] }),
    ...over,
  };
  mockedGet.mockImplementation(async (path: string) => {
    const answer = answers[path];
    return answer ? answer() : { items: [], total: 0 };
  });
}

const asked = (wanted: string) =>
  mockedGet.mock.calls.filter(([path]) => path === wanted).length;

function renderStudio() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/studio/w/ws-1"]}>
        <Routes>
          <Route path="studio/*" element={<StudioLayout />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const listings = () => asked(LISTING);

beforeEach(() => {
  vi.clearAllMocks();
  usePreferences.setState({
    activeWorkspaceId: "ws-1",
    leftRailOpen: false,
    rightPanelOpen: false,
    terminalOpen: false,
  });
  mockedDelete.mockResolvedValue(undefined);
});

afterEach(() => {
  vi.useRealTimers();
});

describe("a workspace on an offline machine", () => {
  it("says which machine and when it was last seen", async () => {
    const seen = new Date();
    seen.setHours(14, 2, 0, 0);
    serve(() => {
      throw offline(seen.toISOString());
    });
    renderStudio();

    const time = seen.toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
    expect(
      await screen.findByText(`office-pc is offline. Last seen ${time}.`),
    ).toBeInTheDocument();
  });

  it("says why a connected machine cannot be used, not that it is offline", async () => {
    serve(() => {
      throw new ApiError({
        status: 503,
        type: "/errors/machine-offline",
        title: "Machine Offline",
        extensions: {
          machine_name: "office-pc",
          last_seen_at: null,
          reason: "Docker is not running on this machine",
        },
      });
    });
    renderStudio();

    expect(
      await screen.findByText(
        "office-pc cannot be used now. Docker is not running on this machine.",
      ),
    ).toBeInTheDocument();
  });

  it("gives the date when the machine was last seen on another day", async () => {
    const seen = "2026-01-05T09:30:00Z";
    serve(() => {
      throw offline(seen);
    });
    renderStudio();

    expect(
      await screen.findByText(
        `office-pc is offline. Last seen ${formatFullDate(seen)}.`,
      ),
    ).toBeInTheDocument();
  });

  it("stays silent when the files answer", async () => {
    serve(() => ({ items: [] }));
    renderStudio();

    await waitFor(() => expect(listings()).toBe(1));
    expect(screen.queryByText(/is offline/)).toBeNull();
    expect(screen.getByRole("heading")).toHaveTextContent(
      "This workspace is ready",
    );
  });

  it("does not call an offline workspace ready", async () => {
    serve(() => {
      throw offline(null);
    });
    renderStudio();

    await screen.findByText("office-pc is offline. It has never connected.");
    expect(screen.getByRole("heading")).toHaveTextContent(
      "This workspace is offline",
    );
  });

  it("stays silent for another kind of 503", async () => {
    serve(() => {
      throw UNREACHABLE;
    });
    renderStudio();

    await waitFor(() => expect(listings()).toBe(1));
    expect(screen.queryByText(/is offline/)).toBeNull();
  });

  it("asks again later and goes away when the machine is back", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let back = false;
    serve(() => {
      if (back) return { items: [] };
      throw offline(null);
    });
    renderStudio();
    await screen.findByText("office-pc is offline. It has never connected.");

    back = true;
    await act(() => vi.advanceTimersByTimeAsync(30_000));

    await waitFor(() => expect(screen.queryByText(/is offline/)).toBeNull());
    expect(listings()).toBe(2);
  });

  it("forgets the workspace after a confirmation and leaves it", async () => {
    let forgotten = false;
    serve(
      () => {
        throw offline(null);
      },
      "remote",
      { [WORKSPACES]: () => ({ items: forgotten ? [] : [WORKSPACE] }) },
    );
    mockedDelete.mockImplementation(async () => {
      forgotten = true;
    });
    renderStudio();

    await userEvent.click(
      await screen.findByRole("button", { name: "Forget this workspace" }),
    );
    expect(mockedDelete).not.toHaveBeenCalled();
    expect(screen.getByText(/The files stay on office-pc/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Forget" }));

    await waitFor(() =>
      expect(mockedDelete).toHaveBeenCalledWith("/workspaces/ws-1?forget=true"),
    );
    await waitFor(() => expect(screen.queryByText(/is offline/)).toBeNull());
    expect(usePreferences.getState().activeWorkspaceId).toBeNull();
  });

  it.each([
    [3, /Its stored files \(3\) are deleted too\./],
    [0, /The files stay on office-pc\.$/],
  ])("says what happens to %i stored files", async (files, words) => {
    serve(
      () => {
        throw offline(null);
      },
      "remote",
      { "/workspaces/ws-1/stored_files/usage": () => ({ files, bytes: 9 }) },
    );
    renderStudio();
    await userEvent.click(
      await screen.findByRole("button", { name: "Forget this workspace" }),
    );
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  it("keeps the dialog and shows why when forgetting is refused", async () => {
    serve(() => {
      throw offline(null);
    });
    mockedDelete.mockRejectedValue(
      new ApiError({
        status: 403,
        type: "/errors/forbidden",
        title: "Forbidden",
        detail: "Only an owner may delete this workspace.",
      }),
    );
    renderStudio();

    await userEvent.click(
      await screen.findByRole("button", { name: "Forget this workspace" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Forget" }));

    expect(
      await screen.findByText(/Only an owner may delete this workspace/),
    ).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(usePreferences.getState().activeWorkspaceId).toBe("ws-1");
  });
});

describe("which workspaces are asked", () => {
  const gone = () => {
    throw offline(null);
  };
  const notice = "office-pc is offline. It has never connected.";

  async function twoIntervals() {
    await act(() => vi.advanceTimersByTimeAsync(60_000));
  }

  // A read of a stopped container's files starts it again.
  it.each(["local", "container", "kubernetes"])(
    "never asks a %s workspace for its files",
    async (kind) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      serve(gone, kind);
      renderStudio();

      await waitFor(() => expect(asked(CHOICES)).toBe(1));
      await twoIntervals();

      expect(listings()).toBe(0);
      expect(screen.queryByText(/is offline/)).toBeNull();
    },
  );

  it("does not ask while the choices are loading", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    serve(gone, "remote", { [CHOICES]: () => new Promise(() => {}) });
    renderStudio();

    await waitFor(() => expect(asked(CHOICES)).toBe(1));
    await twoIntervals();

    expect(listings()).toBe(0);
  });

  it("asks when the provider is not among the choices", async () => {
    // A workspace shared with someone who may not use its machine.
    serve(gone, "remote", { [CHOICES]: () => ({ items: [] }) });
    renderStudio();

    expect(await screen.findByText(notice)).toBeInTheDocument();
  });

  it("reads the workspace itself when the list does not hold it", async () => {
    serve(gone, "remote", { [WORKSPACES]: () => ({ items: [], total: 101 }) });
    renderStudio();

    expect(await screen.findByText(notice)).toBeInTheDocument();
    expect(asked(ROW)).toBe(1);
  });
});

describe("the console's retries", () => {
  it("does not retry a machine that is offline", () => {
    const retry = queryClient.getDefaultOptions().queries?.retry as (
      count: number,
      error: unknown,
    ) => boolean;

    expect(retry(0, offline(null))).toBe(false);
    expect(retry(0, UNREACHABLE)).toBe(true);
  });
});
