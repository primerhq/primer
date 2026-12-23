import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { TemplatesPage } from "./TemplatesPage";
import { apiGet, apiPost, apiPut } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
    apiPut: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);
const mockedPut = vi.mocked(apiPut);

const DOCKER_DOWN = "Docker is not running.";

const MACHINE = {
  id: "wp-1",
  kind: "remote",
  label: "Remote machine",
  machine_kinds: [
    { kind: "local", available: true, reason: null },
    { kind: "container", available: false, reason: DOCKER_DOWN },
  ],
  online: true,
};
const UNREPORTED = {
  id: "wp-2",
  kind: "remote",
  label: "Remote machine",
  machine_kinds: null,
  online: false,
};
const LOCAL = { id: "local", kind: "local", label: "Local" };

// A template with settings the form has no field for.
const ROW = {
  id: "tpl-1",
  description: "build box",
  provider_id: "wp-1",
  backend: {
    kind: "container",
    image: "img:1",
    workdir: "/srv",
    cpu_cores: 2,
  },
  files: [{ path: "notes.txt", source: { kind: "inline", content: "hi" } }],
  env: { TOKEN: "****" },
  init_commands: ["make"],
  state_path: ".keep",
  strict_write_locking: true,
  resources: { cpu_cores: 1 },
  secret_referrer: "user-2",
  access: { owners: ["user-2"], grants: {}, public: false, rev: 4 },
};

function serve(rows: unknown[] = []) {
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/workspace_providers/_choices") {
      return { items: [LOCAL, MACHINE, UNREPORTED] };
    }
    if (path.startsWith("/workspace_templates")) {
      return {
        kind: "offset",
        offset: 0,
        length: rows.length,
        total: rows.length,
        items: rows,
      };
    }
    throw new Error(`unexpected GET ${path}`);
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  serve();
  mockedPost.mockResolvedValue({ id: "new" });
  mockedPut.mockResolvedValue({});
});

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TemplatesPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function pick(select: string, option: string) {
  await userEvent.click(screen.getByRole("combobox", { name: select }));
  await userEvent.click(await screen.findByRole("option", { name: option }));
}

async function openCreate() {
  renderPage();
  const buttons = await screen.findAllByRole("button", {
    name: /new template/i,
  });
  await userEvent.click(buttons[buttons.length - 1] as HTMLElement);
  await userEvent.type(screen.getByLabelText(/^Description/), "a box");
}

async function openEdit() {
  serve([ROW]);
  renderPage();
  await userEvent.click(await screen.findByLabelText("Actions for tpl-1"));
  await userEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
  await waitFor(() =>
    expect(
      screen.getByRole("combobox", { name: "Workspace provider" }),
    ).toHaveTextContent("wp-1"),
  );
}

const save = () => screen.getByRole("button", { name: /save changes/i });
const create = () => screen.getByRole("button", { name: /create template/i });

describe("template kinds on a remote machine", () => {
  it("disables a kind the machine cannot run and says why", async () => {
    await openCreate();
    await pick("Workspace provider", "wp-1 (Remote machine)");
    await userEvent.click(screen.getByRole("combobox", { name: "Backend" }));

    const container = await screen.findByRole("option", { name: "container" });
    expect(container).toHaveAttribute("aria-disabled", "true");
    expect(container).toHaveTextContent(DOCKER_DOWN);
    // A kind the report does not name is not offered either.
    const k8s = screen.getByRole("option", { name: "kubernetes" });
    expect(k8s).toHaveAttribute("aria-disabled", "true");
    expect(k8s).toHaveTextContent("This machine does not offer it.");
    expect(screen.getByRole("option", { name: "local" })).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("shows an error, and keeps the kind, when the machine lacks it", async () => {
    await openCreate();
    await pick("Workspace provider", "local (Local)");
    await pick("Backend", "container");
    await userEvent.type(screen.getByLabelText(/^Image/), "img:1");
    expect(create()).toBeEnabled();

    await pick("Workspace provider", "wp-1 (Remote machine)");

    expect(screen.getByRole("alert")).toHaveTextContent(
      `This machine cannot run container: ${DOCKER_DOWN}`,
    );
    expect(screen.getByRole("combobox", { name: "Backend" })).toHaveTextContent(
      "container",
    );
    expect(create()).toBeDisabled();
  });

  it("offers every kind for a machine that has reported nothing", async () => {
    await openCreate();
    await pick("Workspace provider", "wp-2 (Remote machine)");
    expect(
      screen.getByText("This machine has not reported what it can run."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("combobox", { name: "Backend" }));
    for (const option of await screen.findAllByRole("option")) {
      expect(option).not.toHaveAttribute("aria-disabled", "true");
    }
  });

  it("saves an unrelated edit while the stored kind is down", async () => {
    await openEdit();
    expect(screen.getByRole("alert")).toHaveTextContent(DOCKER_DOWN);
    expect(save()).toBeEnabled();
  });
});

describe("editing a template", () => {
  it("sends back what the form does not show", async () => {
    await openEdit();
    await userEvent.clear(screen.getByLabelText(/^Description/));
    await userEvent.type(screen.getByLabelText(/^Description/), "new name");
    await userEvent.click(save());

    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    expect(mockedPut.mock.calls[0]).toEqual([
      "/workspace_templates/tpl-1",
      { ...ROW, description: "new name" },
    ]);
  });

  it("empties the init commands when they are cleared", async () => {
    await openEdit();
    await userEvent.clear(screen.getByLabelText("Init commands"));
    await userEvent.click(save());

    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    expect(mockedPut.mock.calls[0]?.[1]).toMatchObject({ init_commands: [] });
  });

  it("drops the other kind's settings when the kind changes", async () => {
    await openEdit();
    await pick("Backend", "local");
    await userEvent.click(save());

    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    const body = mockedPut.mock.calls[0]?.[1] as { backend: unknown };
    expect(body.backend).toEqual({ kind: "local", privileged: false });
  });
});
