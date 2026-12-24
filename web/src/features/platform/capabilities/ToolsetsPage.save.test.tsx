import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiGet, apiPost, apiPut } from "@/api/client";
import { ToolsetsPage } from "./ToolsetsPage";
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

// What a read serves in place of a stored secret; the server puts the secret
// back when the same text is sent.
const MASK = "**********";

type Row = Full<Omit<Schemas["Toolset"], "config">> & { id: string };

const HTTP: Row & {
  config: Full<Omit<Schemas["McpConfig"], "config">> & {
    config: Full<Schemas["HttpConfig"]>;
  };
} = {
  id: "web-tools",
  access: ACCESS,
  provider: "mcp",
  secret_referrer: "user-1",
  config: {
    transport: "http",
    read_timeout_seconds: 77,
    config: {
      url: "https://mcp.example.com/mcp",
      headers: { Authorization: MASK },
      oauth: {
        grant: "client_credentials",
        scopes: ["read"],
        resource_uri: "https://mcp.example.com/mcp",
        static_client: { client_id: "cid", client_secret: MASK },
        token_endpoint: "https://auth.example.com/token",
        client_name: "my-primer",
      },
    },
  },
};

const STDIO: Row & {
  config: Full<Omit<Schemas["McpConfig"], "config">> & {
    config: Full<Schemas["StdioConfig"]>;
  };
} = {
  id: "local-tools",
  access: ACCESS,
  provider: "mcp",
  secret_referrer: "user-1",
  config: {
    transport: "stdio",
    read_timeout_seconds: 42,
    // One argument holds line breaks: the textarea shows it on several lines.
    config: { command: ["sh", "-c", "a\nb"], env: { TOKEN: MASK } },
  },
};

const PYTHON: Row & { config: Full<Schemas["PythonConfig"]> } = {
  id: "py-tools",
  access: ACCESS,
  provider: "python",
  secret_referrer: "user-1",
  config: {
    source: "x = 1",
    source_version: 4,
    default_timeout_seconds: 9,
    env: { KEY: MASK },
    image: "python:3.12",
    allow_network: true,
  },
};

beforeEach(() => vi.clearAllMocks());

async function open(row: { id: string }) {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === `/toolsets/${row.id}`) return row;
    return { items: [], tools: [], state: "disconnected" };
  });
  vi.mocked(apiPost).mockResolvedValue({ items: [] });
  vi.mocked(apiPut).mockResolvedValue(row);
  renderPage(<ToolsetsPage />, "toolsets", `/platform/toolsets/${row.id}`);
  await screen.findByText("Provider:", { exact: false });
}

const save = () =>
  userEvent.click(screen.getByRole("button", { name: /save changes/i }));

async function sentBody(id: string) {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe(`/toolsets/${id}`);
  return body;
}

describe("creating a toolset", () => {
  it("creates the kind of toolset that was picked", async () => {
    vi.mocked(apiGet).mockResolvedValue({ items: [], tools: [] });
    vi.mocked(apiPost).mockResolvedValue({ id: "py-new" });
    renderPage(<ToolsetsPage />, "toolsets", "/platform/toolsets/new");
    await userEvent.click(screen.getByRole("combobox", { name: "Provider" }));
    await userEvent.click(
      await screen.findByRole("option", { name: "Python" }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: /create toolset/i }),
    );
    await waitFor(() =>
      expect(apiPost).toHaveBeenCalledWith(
        "/toolsets",
        expect.objectContaining({ provider: "python" }),
      ),
    );
  });
});

describe("saving a toolset keeps every setting", () => {
  it("keeps the timeout, the sign-in and the masked header of an HTTP server", async () => {
    await open(HTTP);
    await save();
    expect(await sentBody("web-tools")).toEqual(HTTP);
  });

  it("changes only the address that was edited", async () => {
    await open(HTTP);
    await userEvent.type(
      screen.getByDisplayValue("https://mcp.example.com/mcp"),
      "/v2",
    );
    await save();
    expect(await sentBody("web-tools")).toEqual({
      ...HTTP,
      config: {
        ...HTTP.config,
        config: {
          ...HTTP.config.config,
          url: "https://mcp.example.com/mcp/v2",
        },
      },
    });
  });

  it("removes a header the person removed", async () => {
    await open(HTTP);
    await userEvent.click(
      screen.getByRole("button", { name: "Remove Key entry" }),
    );
    await save();
    expect(await sentBody("web-tools")).toEqual({
      ...HTTP,
      config: {
        ...HTTP.config,
        config: { ...HTTP.config.config, headers: {} },
      },
    });
  });

  it("does not split a stored command argument that holds line breaks", async () => {
    await open(STDIO);
    await save();
    expect(await sentBody("local-tools")).toEqual(STDIO);
  });

  it("keeps the settings a Python toolset's form does not show", async () => {
    await open(PYTHON);
    await userEvent.click(
      screen.getByRole("switch", { name: "Allow network" }),
    );
    await save();
    expect(await sentBody("py-tools")).toEqual({
      ...PYTHON,
      config: { ...PYTHON.config, allow_network: false },
    });
  });
});
