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
const OFFLINE = { ...MACHINE, id: "wp-4", online: false };
const LIMITED = {
  ...MACHINE,
  id: "wp-5",
  machine_kinds: [
    { kind: "local", available: true, reason: "privileged templates only" },
  ],
};
const LIMITED_OFFLINE = { ...LIMITED, id: "wp-6", online: false };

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
      return {
        items: [LOCAL, MACHINE, UNREPORTED, OFFLINE, LIMITED, LIMITED_OFFLINE],
      };
    }
    if (path === "/workspace_templates/tpl-1") return rows[0];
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

async function openEdit(row: Record<string, unknown> = ROW) {
  serve([row]);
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

  it("says an offline machine's kinds are its last report", async () => {
    const sentence = "This machine is offline. This is its last report.";
    await openCreate();
    await pick("Workspace provider", "wp-1 (Remote machine)");
    expect(screen.queryByText(sentence)).toBeNull();

    await pick("Workspace provider", "wp-4 (Remote machine)");
    expect(screen.getByText(sentence)).toBeInTheDocument();

    // Never reported: there is no last report to speak of.
    await pick("Workspace provider", "wp-2 (Remote machine)");
    expect(screen.queryByText(sentence)).toBeNull();
    expect(
      screen.getByText("This machine has not reported what it can run."),
    ).toBeInTheDocument();
  });

  it("says what an available kind is limited to on the machine", async () => {
    const limit = "On this machine: privileged templates only.";
    await openCreate();
    await pick("Workspace provider", "wp-5 (Remote machine)");
    expect(screen.getByText(limit)).toBeInTheDocument();

    await pick("Workspace provider", "wp-6 (Remote machine)");
    expect(
      screen.getByText(
        `This machine is offline. This is its last report. ${limit}`,
      ),
    ).toBeInTheDocument();

    await pick("Workspace provider", "wp-1 (Remote machine)");
    expect(screen.queryByText(/On this machine:/)).toBeNull();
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

describe("init commands", () => {
  const SCRIPT = [
    "cat > app.py <<'EOF'\ndef main():\n    print(1)\n\nEOF",
    "  make  ",
  ];
  const HELP = "One command per line, run after files land.";

  async function saved(): Promise<unknown> {
    await userEvent.click(save());
    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    const body = mockedPut.mock.calls[0]?.[1] as { init_commands: unknown };
    return body.init_commands;
  }

  it("sends the stored commands as they are when the field is not changed", async () => {
    await openEdit({ ...ROW, init_commands: SCRIPT });
    await userEvent.type(screen.getByLabelText(/^Description/), "!");

    expect(await saved()).toEqual(SCRIPT);
  });

  it("splits changed text per line", async () => {
    await openEdit({ ...ROW, init_commands: SCRIPT });
    await userEvent.type(screen.getByLabelText("Init commands"), "\nls");

    expect(await saved()).toEqual([
      "cat > app.py <<'EOF'",
      "def main():",
      "print(1)",
      "EOF",
      "make",
      "ls",
    ]);
  });

  it("warns that changing the field splits a command of several lines", async () => {
    await openEdit({ ...ROW, init_commands: SCRIPT });

    expect(screen.getByLabelText("Init commands")).toHaveAccessibleDescription(
      `${HELP} A stored command spans several lines: changing this field splits it.`,
    );
  });

  it("says nothing of splitting when every stored command is one line", async () => {
    await openEdit();

    expect(screen.getByLabelText("Init commands")).toHaveAccessibleDescription(
      HELP,
    );
  });
});

describe("a local template on a remote machine", () => {
  it("ties the privileged warning to the switch", async () => {
    await openCreate();
    await pick("Workspace provider", "local (Local)");
    await pick("Backend", "local");

    expect(
      screen.getByRole("switch", { name: "Privileged" }),
    ).toHaveAccessibleDescription(
      /A privileged template runs without the sandbox/,
    );
  });

  it("warns that a privileged template needs the machine owner's approval", async () => {
    await openCreate();
    await pick("Workspace provider", "wp-1 (Remote machine)");
    await pick("Backend", "local");
    const warning = screen.getByText(/The machine's owner must also allow it/);
    expect(warning).toBeInTheDocument();
    expect(warning.textContent).toContain("local.allow_privileged");
    // The full remote sentence: the rights belong to the machine's user.
    expect(warning.textContent).toContain(
      "with all the rights of the user the machine program runs as",
    );
    // The warning is there with the switch off too: it names the condition.
    expect(screen.getByRole("switch", { name: "Privileged" })).toBeEnabled();
  });

  it("names primer's own user, not a machine, for a local provider", async () => {
    await openCreate();
    await pick("Workspace provider", "local (Local)");
    await pick("Backend", "local");
    const warning = screen.getByText(
      /A privileged template runs without the sandbox/,
    );
    expect(warning.textContent).toContain(
      "with all the rights of the user primer runs as",
    );
    // No machine's owner is involved for a provider on primer's own machine.
    expect(warning.textContent).not.toContain("machine's owner");
    expect(warning.textContent).not.toContain("local.allow_privileged");
  });

  it("sends the privileged flag for a local template", async () => {
    await openCreate();
    await pick("Workspace provider", "wp-1 (Remote machine)");
    await pick("Backend", "local");
    await userEvent.click(screen.getByRole("switch", { name: "Privileged" }));
    await userEvent.click(create());

    await waitFor(() => expect(mockedPost).toHaveBeenCalled());
    const body = mockedPost.mock.calls[0]?.[1] as { backend: unknown };
    expect(body.backend).toEqual({ kind: "local", privileged: true });
  });
});

describe("a kubernetes template", () => {
  const K8S_MACHINE = {
    id: "wp-3",
    kind: "remote",
    label: "Kubernetes machine",
    browser_image: "registry/ws-browser:1",
    machine_kinds: [{ kind: "kubernetes", available: true, reason: null }],
    online: true,
  };

  function serveK8s(rows: unknown[] = []) {
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/workspace_providers/_choices") {
        return { items: [LOCAL, K8S_MACHINE] };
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

  it("shows the image field the kind needs and sends it", async () => {
    serveK8s();
    await openCreate();
    await pick("Workspace provider", "wp-3 (Kubernetes machine)");
    await pick("Backend", "kubernetes");
    const field = screen.getByLabelText<HTMLInputElement>(/^Image/);
    expect(
      [...(field.list?.options ?? [])].map((o) => [o.value, o.textContent]),
    ).toEqual([["registry/ws-browser:1", "With a browser"]]);
    await userEvent.type(field, "registry/ws:1");
    await userEvent.click(create());

    await waitFor(() => expect(mockedPost).toHaveBeenCalled());
    const body = mockedPost.mock.calls[0]?.[1] as { backend: unknown };
    expect(body.backend).toEqual({
      kind: "kubernetes",
      image: "registry/ws:1",
    });
  });
});
