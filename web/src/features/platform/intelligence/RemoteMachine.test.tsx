import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ApiError, apiDelete, apiGet, apiPost } from "@/api/client";
import { ProvidersPage } from "./ProvidersPage";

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
const mockedDelete = vi.mocked(apiDelete);

const TOKEN = "made-up-join-token";
const MACHINE_PATH = "/workspace_providers/wp-1/machine";
const ROW = {
  id: "wp-1",
  provider: "remote",
  config: { kind: "remote", machine_name: "office-pc" },
};
const NEVER = {
  status: "never_joined",
  machine_name: "office-pc",
  last_seen_at: null,
  report: null,
  leftovers: [],
};
const ONLINE = {
  status: "online",
  machine_name: "office-pc",
  last_seen_at: "2026-01-05T09:30:00Z",
  report: {
    runner_version: "1.2.3",
    os: "Windows 11",
    arch: "amd64",
    sandbox: null,
    kinds: [
      { kind: "local", available: true, reason: null },
      {
        kind: "container",
        available: false,
        reason: "Docker is not running.",
      },
    ],
    workspace_ids: ["ws-kept", "ws-left"],
  },
  leftovers: ["ws-left"],
};

let machine: () => unknown;

function refusal(status: number, detail: string): ApiError {
  return new ApiError({ status, title: "Refused", detail });
}

beforeEach(() => {
  vi.clearAllMocks();
  machine = () => NEVER;
  mockedGet.mockImplementation(async (path: string) => {
    if (path === MACHINE_PATH) return machine();
    if (path.startsWith("/capabilities")) {
      return { version: "1", extras: {}, speech: {} };
    }
    if (path.startsWith("/workspace_providers?")) {
      return { kind: "offset", offset: 0, length: 1, total: 1, items: [ROW] };
    }
    return { items: [], total: 0 };
  });
  mockedPost.mockImplementation(async (path: string) => {
    if (path === "/workspace_providers") return ROW;
    if (path === "/workspace_providers/wp-1/join_token") {
      return { token: TOKEN, expires_at: "2026-01-05T10:30:00Z" };
    }
    if (path === "/workspaces/find") return { items: [{ id: "ws-kept" }] };
    throw new Error(`unexpected POST ${path}`);
  });
  mockedDelete.mockResolvedValue(undefined);
});

afterEach(() => {
  vi.useRealTimers();
});

function renderPage(url = "/platform/providers") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <ProvidersPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

async function createMachine() {
  const client = renderPage();
  await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
  const buttons = await screen.findAllByRole("button", {
    name: /new workspace/i,
  });
  await userEvent.click(buttons[buttons.length - 1] as HTMLElement);
  await userEvent.click(
    screen.getByRole("combobox", { name: "Provider backend" }),
  );
  await userEvent.click(
    await screen.findByRole("option", { name: "Remote machine" }),
  );
  await userEvent.type(screen.getByLabelText("Machine name"), "office-pc");
  await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
  await screen.findByDisplayValue(TOKEN);
  return client;
}

const joinDialog = () => screen.getByRole("dialog", { name: /^join/i });
const polls = () =>
  mockedGet.mock.calls.filter(([path]) => path === MACHINE_PATH).length;

function leavingIsGuarded(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

describe("joining a machine after it is registered", () => {
  it("shows the commands, and the token in its own box", async () => {
    await createMachine();
    const dialog = joinDialog();

    for (const command of [
      'uv tool install "primer-ai[runner]"',
      `primer-runner join ${window.location.origin}`,
      "primer-runner start",
    ]) {
      expect(within(dialog).getByText(command)).toBeInTheDocument();
    }
    expect(within(dialog).getByLabelText("Join token")).toHaveValue(TOKEN);
    expect(within(dialog).getByText(/Shown once/)).toBeInTheDocument();
    // The token is nowhere in the text a person copies as a command.
    expect(dialog.textContent).not.toContain(TOKEN);
  });

  it("copies the token alone and each command alone", async () => {
    const user = userEvent.setup();
    await createMachine();

    await user.click(screen.getByRole("button", { name: "Copy join token" }));
    expect(await navigator.clipboard.readText()).toBe(TOKEN);

    await user.click(screen.getByRole("button", { name: "Copy join command" }));
    expect(await navigator.clipboard.readText()).toBe(
      `primer-runner join ${window.location.origin}`,
    );
  });

  it("keeps the token out of the query and mutation caches", async () => {
    const client = await createMachine();
    const held = JSON.stringify([
      client
        .getQueryCache()
        .getAll()
        .map((q) => [q.queryKey, q.state.data]),
      client
        .getMutationCache()
        .getAll()
        .map((m) => [m.state.variables, m.state.data]),
    ]);
    expect(held).toContain("office-pc");
    expect(held).not.toContain(TOKEN);
  });

  it("changes to Connected when the machine arrives, then stops asking", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    await createMachine();
    expect(
      await screen.findByText("Waiting for the machine to connect."),
    ).toBeInTheDocument();

    machine = () => ONLINE;
    await act(() => vi.advanceTimersByTimeAsync(3_000));
    expect(await screen.findByText("Connected.")).toBeInTheDocument();

    const asked = polls();
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(polls()).toBe(asked);
  });

  it("says so when the machine cannot be checked, and keeps asking", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    machine = () => {
      throw refusal(502, "bad gateway");
    };
    await createMachine();
    expect(
      await screen.findByText(/Could not check the machine/),
    ).toBeInTheDocument();

    machine = () => ONLINE;
    await act(() => vi.advanceTimersByTimeAsync(3_000));
    expect(await screen.findByText("Connected.")).toBeInTheDocument();
  });

  it("asks before closing while the machine has not joined", async () => {
    await createMachine();
    await screen.findByText("Waiting for the machine to connect.");
    expect(leavingIsGuarded()).toBe(true);

    await userEvent.keyboard("{Escape}");
    const ask = screen.getByRole("dialog", {
      name: "Close before the machine joins?",
    });
    await userEvent.click(within(ask).getByRole("button", { name: "Cancel" }));
    expect(screen.getByDisplayValue(TOKEN)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Done" }));
    await userEvent.click(screen.getByRole("button", { name: "Close anyway" }));
    await waitFor(() => expect(screen.queryByDisplayValue(TOKEN)).toBeNull());
    expect(leavingIsGuarded()).toBe(false);
  });

  it("closes at once after the machine joined", async () => {
    machine = () => ONLINE;
    await createMachine();
    await screen.findByText("Connected.");
    expect(leavingIsGuarded()).toBe(false);

    await userEvent.click(screen.getByRole("button", { name: "Done" }));

    await waitFor(() => expect(screen.queryByDisplayValue(TOKEN)).toBeNull());
  });

  it("offers to try again when no token was made", async () => {
    mockedPost.mockImplementation(async (path: string) => {
      if (path === "/workspaces/find") return { items: [] };
      throw refusal(403, "Only an admin may do this.");
    });
    renderPage("/platform/providers/machines/wp-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "New join token" }),
    );

    expect(
      await screen.findByText(/Only an admin may do this/),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(
        mockedPost.mock.calls.filter(([p]) => p.endsWith("/join_token")),
      ).toHaveLength(2),
    );
  });
});

describe("the machine page", () => {
  it("opens from the provider row and closes back to the list", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("tab", { name: "Workspace" }));
    await userEvent.click(
      await screen.findByRole("button", { name: "Open machine wp-1" }),
    );
    const page = await screen.findByRole("dialog", { name: "office-pc" });

    await userEvent.click(within(page).getByRole("button", { name: "Close" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(
      screen.getByRole("button", { name: "Open machine wp-1" }),
    ).toBeInTheDocument();
  });

  it("tells the status, system, kinds, workspaces and leftovers", async () => {
    machine = () => ONLINE;
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });

    expect(
      await within(page).findByText(/^Online\. Last seen /),
    ).toBeInTheDocument();
    expect(within(page).getByText("Windows 11, amd64")).toBeInTheDocument();
    expect(within(page).getByText("1.2.3")).toBeInTheDocument();
    expect(within(page).getByText("Available")).toBeInTheDocument();
    expect(
      within(page).getByText("Docker is not running."),
    ).toBeInTheDocument();
    expect(
      await within(page).findByRole("link", { name: "ws-kept" }),
    ).toHaveAttribute("href", "/studio/w/ws-kept");
    expect(within(page).getByText("ws-left")).toBeInTheDocument();
    expect(
      within(page).getByText(
        "Anyone who may use this machine can run commands on it.",
      ),
    ).toBeInTheDocument();
    expect(mockedPost).toHaveBeenCalledWith(
      "/workspaces/find",
      expect.objectContaining({
        predicate: {
          kind: "predicate",
          left: { kind: "field", name: "provider_id" },
          op: "=",
          right: { kind: "value", value: "wp-1" },
        },
      }),
      expect.anything(),
    );
  });

  it.each([
    { total: 130, note: "Showing the first 100 of 130." },
    { total: 100, note: null },
  ])(
    "says when it shows only some workspaces: $total",
    async ({ total, note }) => {
      const items = Array.from({ length: 100 }, (_, i) => ({ id: `ws-${i}` }));
      mockedPost.mockImplementation(async (path: string) => {
        if (path === "/workspaces/find") return { items, total };
        throw new Error(`unexpected POST ${path}`);
      });
      renderPage("/platform/providers/machines/wp-1");

      await screen.findByRole("link", { name: "ws-99" });

      expect(screen.queryByText(/Showing the first/)?.textContent ?? null).toBe(
        note,
      );
    },
  );

  it("names the sandbox level in words when the machine offers local workspaces", async () => {
    machine = () => ({
      ...ONLINE,
      report: {
        ...ONLINE.report,
        sandbox: "sandbox-exec",
        kinds: [
          { kind: "local", available: true, reason: null },
          {
            kind: "container",
            available: false,
            reason: "Docker is not running.",
          },
        ],
      },
    });
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });

    expect(
      await within(page).findByText(
        "Local workspaces run in the macOS sandbox, unless the template is privileged.",
      ),
    ).toBeInTheDocument();
  });

  it("names bubblewrap when the machine runs Linux", async () => {
    machine = () => ({
      ...ONLINE,
      report: { ...ONLINE.report, sandbox: "bwrap" },
    });
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });

    expect(
      await within(page).findByText(
        "Local workspaces run in a bubblewrap sandbox, unless the template is privileged.",
      ),
    ).toBeInTheDocument();
  });

  it("says local workspaces need a privileged template without a sandbox", async () => {
    machine = () => ({
      ...ONLINE,
      report: { ...ONLINE.report, sandbox: "unavailable" },
    });
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });

    expect(
      await within(page).findByText(
        "No sandbox: local workspaces need a privileged template.",
      ),
    ).toBeInTheDocument();
  });

  it("shows no sandbox line for an unknown level", async () => {
    machine = () => ({
      ...ONLINE,
      report: { ...ONLINE.report, sandbox: "mystery-box" },
    });
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });
    await within(page).findByText("Docker is not running.");

    expect(within(page).queryByText(/sandbox/i)).toBeNull();
  });

  it("shows no sandbox line when local cannot run on the machine", async () => {
    machine = () => ({
      ...ONLINE,
      report: {
        ...ONLINE.report,
        sandbox: "bwrap",
        kinds: [
          {
            kind: "local",
            available: false,
            reason: "Switched off by the owner of this machine (local.enabled)",
          },
        ],
      },
    });
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });
    await within(page).findByText(/Switched off by the owner/);

    expect(within(page).queryByText(/sandbox/i)).toBeNull();
  });

  it.each([
    { post_quantum_key: false, lines: 1 },
    { post_quantum_key: true, lines: 0 },
  ])(
    "asks for an update only for an older key: $post_quantum_key",
    async ({ post_quantum_key, lines }) => {
      machine = () => ({ ...ONLINE, post_quantum_key });
      renderPage("/platform/providers/machines/wp-1");
      const page = await screen.findByRole("dialog", { name: "office-pc" });

      await within(page).findByText("1.2.3");
      expect(within(page).queryAllByText(/^An older kind\./)).toHaveLength(
        lines,
      );
    },
  );

  it("says what an available kind is limited to", async () => {
    machine = () => ({
      ...ONLINE,
      report: {
        ...ONLINE.report,
        kinds: [
          {
            kind: "local",
            available: true,
            reason: "privileged templates only",
          },
        ],
      },
    });
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });

    expect(
      await within(page).findByText("Available: privileged templates only"),
    ).toBeInTheDocument();
  });

  it("shows no sandbox line when the machine offers no local workspaces", async () => {
    machine = () => ({
      ...ONLINE,
      report: {
        ...ONLINE.report,
        sandbox: "bwrap",
        kinds: [
          {
            kind: "container",
            available: false,
            reason: "Docker is not running.",
          },
        ],
      },
    });
    renderPage("/platform/providers/machines/wp-1");
    const page = await screen.findByRole("dialog", { name: "office-pc" });
    await within(page).findByText("Docker is not running.");

    expect(within(page).queryByText(/sandbox/i)).toBeNull();
  });

  it("has nothing to disconnect on a machine that never joined", async () => {
    renderPage("/platform/providers/machines/wp-1");

    expect(await screen.findByText("Never joined.")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Disconnect this machine" }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "New join token" }),
    ).toBeInTheDocument();
  });

  it("deletes a leftover after a confirmation", async () => {
    machine = () => ONLINE;
    renderPage("/platform/providers/machines/wp-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "Delete ws-left" }),
    );
    expect(mockedDelete).not.toHaveBeenCalled();
    expect(
      screen.getByText(/files of ws-left on office-pc/),
    ).toBeInTheDocument();

    machine = () => ({ ...ONLINE, leftovers: [] });
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));

    await waitFor(() =>
      expect(mockedDelete).toHaveBeenCalledWith(
        "/workspace_providers/wp-1/machine/leftovers/ws-left",
      ),
    );
    await waitFor(() => expect(screen.queryByText("ws-left")).toBeNull());
  });

  it("shows why a leftover could not be deleted", async () => {
    machine = () => ONLINE;
    mockedDelete.mockRejectedValue(
      refusal(409, "A workspace with this id exists."),
    );
    renderPage("/platform/providers/machines/wp-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "Delete ws-left" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));

    expect(
      await screen.findByText(/A workspace with this id exists/),
    ).toBeInTheDocument();
  });

  it("disconnects the machine after a confirmation", async () => {
    machine = () => ONLINE;
    renderPage("/platform/providers/machines/wp-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "Disconnect this machine" }),
    );
    expect(mockedDelete).not.toHaveBeenCalled();

    machine = () => ({ ...ONLINE, status: "offline", leftovers: [] });
    await userEvent.click(screen.getByRole("button", { name: "Disconnect" }));

    await waitFor(() =>
      expect(mockedDelete).toHaveBeenCalledWith(MACHINE_PATH),
    );
    expect(await screen.findByText(/^Offline\. /)).toBeInTheDocument();
  });

  it("warns that a new token disconnects the machine now", async () => {
    const problems = vi.spyOn(console, "error");
    machine = () => ONLINE;
    renderPage("/platform/providers/machines/wp-1");
    await userEvent.click(
      await screen.findByRole("button", { name: "New join token" }),
    );
    expect(screen.getByText(/office-pc disconnects now/)).toBeInTheDocument();
    expect(mockedPost).not.toHaveBeenCalledWith(
      "/workspace_providers/wp-1/join_token",
      expect.anything(),
    );

    machine = () => ({ ...ONLINE, status: "offline" });
    await userEvent.click(
      screen.getByRole("button", { name: "Make a new token" }),
    );

    expect(await screen.findByDisplayValue(TOKEN)).toBeInTheDocument();
    // The status read before the token was made is not taken for a join.
    expect(
      await screen.findByText("Waiting for the machine to connect."),
    ).toBeInTheDocument();
    // The panel and the join window are open together, each with its own key.
    expect(problems).not.toHaveBeenCalled();
  });

  it("keeps the last answer, under one notice, when a refresh fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    machine = () => ONLINE;
    renderPage("/platform/providers/machines/wp-1");
    await screen.findByText(/^Online\. /);

    machine = () => {
      throw refusal(502, "bad gateway");
    };
    await act(() => vi.advanceTimersByTimeAsync(10_000));

    expect(
      await screen.findByText("Could not refresh. This is the last answer."),
    ).toBeInTheDocument();
    expect(screen.getByText(/^Online\. /)).toBeInTheDocument();
    // One ask per poll: nothing is retried in between.
    expect(polls()).toBe(2);
  });

  it("shows a failed read with a way to try again", async () => {
    let broken = true;
    machine = () => {
      if (broken) throw refusal(404, "No such provider.");
      return NEVER;
    };
    renderPage("/platform/providers/machines/wp-1");
    expect(await screen.findByText(/No such provider/)).toBeInTheDocument();

    broken = false;
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await screen.findByText("Never joined.")).toBeInTheDocument();
  });
});
