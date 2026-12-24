import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApiError, apiGet, apiPut } from "@/api/client";
import { TemplatesPage } from "./TemplatesPage";
import {
  ACCESS,
  renderPage,
  type Full,
  type Schemas,
} from "../shared/save-test-kit";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

const MASK = "**********";

type Row = Full<Omit<Schemas["WorkspaceTemplate"], "backend">>;

const CONTAINER: Row & {
  backend: Full<Schemas["ContainerTemplateConfig"]>;
} = {
  id: "tpl-1",
  description: "build box",
  access: ACCESS,
  provider_id: "wp-1",
  backend: {
    kind: "container",
    image: "img:1",
    entrypoint: ["sh"],
    user: "1000",
    workdir: "/srv",
    cpu_cores: 2,
    memory_bytes: 1024,
    extra_mounts: [{ host: "/data", container: "/data", readonly: true }],
    network: { egress: "deny_all" },
  },
  files: [
    {
      path: "notes.txt",
      source: { kind: "inline", content: "hi" },
      mode: "0644",
    },
  ],
  env: { TOKEN: MASK },
  init_commands: ["make\nmake test"],
  state_path: ".keep",
  tmp_path: ".scratch",
  strict_write_locking: true,
  resources: {
    cpu_cores: 1,
    memory_bytes: 2048,
    network: "egress",
    disk_bytes: 4096,
  },
  secret_referrer: "user-2",
};

const KUBERNETES: Row & {
  backend: Full<Schemas["KubernetesTemplateConfig"]>;
} = {
  ...CONTAINER,
  backend: {
    kind: "kubernetes",
    image: "img:1",
    entrypoint: ["sh"],
    args: ["-c", "true"],
    workdir: "/srv",
    cpu_request: "1",
    cpu_limit: "2",
    memory_request: "1Gi",
    memory_limit: "2Gi",
    pvc_size: "5Gi",
    pvc_access_modes: ["ReadWriteMany"],
    storage_class: "fast",
    extra_volumes: [{ name: "cache", emptyDir: {} }],
    extra_volume_mounts: [
      { name: "cache", mountPath: "/cache", readOnly: false },
    ],
    network_policy_name: "deny",
    pod_overrides: { priorityClassName: "low" },
    container_security_context_overrides: { runAsNonRoot: true },
    node_selector: { disk: "ssd" },
    tolerations: [
      { key: "gpu", operator: "Equal", value: "yes", effect: "NoSchedule" },
    ],
    gpu: { count: 1, resource_name: "nvidia.com/gpu" },
    service_account_name: "builder",
    image_pull_policy: "Always",
  },
};

const LOCAL = { id: "wp-1", kind: "local", label: "Local" };
// A remote machine that is offline and last said it cannot run containers.
const MACHINE = {
  id: "wp-9",
  kind: "remote",
  label: "Remote machine",
  machine_kinds: [
    { kind: "container", available: false, reason: "Docker is not running." },
  ],
  online: false,
};

beforeEach(() => vi.clearAllMocks());

// `served` answers each read of the one row, in order; the last one repeats.
async function open(row: object, ...later: Array<object | Error>) {
  const served = [row, ...later];
  let reads = 0;
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/workspace_providers/_choices") {
      return { items: [LOCAL, MACHINE] };
    }
    if (path === "/workspace_templates/tpl-1") {
      const next = served[Math.min(reads++, served.length - 1)];
      if (next instanceof Error) throw next;
      return next;
    }
    return { kind: "offset", offset: 0, length: 1, total: 1, items: [row] };
  });
  vi.mocked(apiPut).mockResolvedValue(row);
  renderPage(<TemplatesPage />, "templates", "/platform/templates");
  await userEvent.click(await screen.findByLabelText("Actions for tpl-1"));
  await userEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
  await waitFor(() =>
    expect(screen.getByLabelText(/^Description/)).toHaveValue("build box"),
  );
}

const save = () =>
  userEvent.click(screen.getByRole("button", { name: /save changes/i }));

async function sentBody() {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe("/workspace_templates/tpl-1");
  return body;
}

async function rename(value: string) {
  await userEvent.clear(screen.getByLabelText(/^Description/));
  await userEvent.type(screen.getByLabelText(/^Description/), value);
}

describe("saving a template keeps every setting", () => {
  it.each([CONTAINER, KUBERNETES])(
    "$backend.kind: saved untouched",
    async (row) => {
      await open(row);
      await save();
      expect(await sentBody()).toEqual(row);
    },
  );

  it("sends a remote machine's template as stored", async () => {
    const row = { ...CONTAINER, provider_id: MACHINE.id };
    await open(row);
    await save();
    expect(await sentBody()).toEqual(row);
  });

  it("changes only the image that was edited", async () => {
    await open(CONTAINER);
    await userEvent.type(screen.getByLabelText(/^Image/), "0");
    await save();
    expect(await sentBody()).toEqual({
      ...CONTAINER,
      backend: { ...CONTAINER.backend, image: "img:10" },
    });
  });

  it("clears the environment the person emptied", async () => {
    await open(CONTAINER);
    await userEvent.click(
      screen.getByRole("button", { name: "Remove Key entry" }),
    );
    await save();
    expect(await sentBody()).toEqual({ ...CONTAINER, env: {} });
  });

  it("does not overwrite files added since it was opened", async () => {
    const theirs = {
      ...CONTAINER,
      files: [
        ...CONTAINER.files,
        { path: "more.txt", source: { kind: "inline", content: "new" } },
      ],
    };
    await open(CONTAINER, theirs);
    await rename("mine");
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "changed since you opened it",
    );
    expect(apiPut).not.toHaveBeenCalled();
    await save();
    expect(await sentBody()).toEqual({ ...theirs, description: "mine" });
  });

  it("says so, and keeps what was typed, when the template is gone", async () => {
    await open(
      CONTAINER,
      new ApiError({ status: 404, title: "Not Found", detail: "gone" }),
    );
    await rename("mine");
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "no longer exists",
    );
    expect(screen.getByLabelText(/^Description/)).toHaveValue("mine");
    expect(apiPut).not.toHaveBeenCalled();
  });
});
