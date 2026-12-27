import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiGet, apiPost, apiPut } from "@/api/client";
import { ProvidersPage } from "./ProvidersPage";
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
const BAD_JSON = "Enter a JSON object, or leave the pane empty.";

// ---- the field metadata GET {path}/_types serves --------------------------

const text = (key: string, type = "text") => ({ key, type });
const models = text("models", "model_list");
const API_KEY = { key: "api_key", label: "API key", type: "password" };
const URL_KEY = [text("url", "url"), API_KEY];
const PG = {
  config_fields: [
    text("hostname"),
    text("port", "number"),
    text("username"),
    text("password", "password"),
    text("database"),
  ],
};
const PASS_ENV = { key: "pass_env", label: "Pass-through variables" };
const TYPES: Record<string, Record<string, object>> = {
  "/llm_providers": {
    openresponses: {
      config_fields: [
        ...URL_KEY,
        { key: "flavor", type: "enum", options: ["openai", "vllm"] },
      ],
      limits: true,
    },
    openrouter: {
      config_fields: [
        API_KEY,
        { key: "app_name", label: "App name" },
        text("app_url", "url"),
      ],
      limits: true,
    },
    claude_code: {
      config_fields: [text("binary_path"), PASS_ENV],
      limits: true,
    },
    codex: {
      config_fields: [text("binary_path"), text("codex_home"), PASS_ENV],
      limits: true,
    },
  },
  "/embedding_providers": {
    openai: {
      config_fields: [...URL_KEY, text("flavor")],
      row_fields: [models],
      limits: true,
    },
  },
  "/cross_encoder_providers": {
    huggingface: {
      config_fields: [text("token", "password")],
      row_fields: [models],
      limits: true,
    },
  },
  "/ssp": { pgvector: PG, lance: { config_fields: [text("path")] } },
  "/web_search_providers": { tavily: { config_fields: ["api_key"] } },
  "/web_fetch_providers": { jina: { config_fields: ["api_key"] } },
  "/artifact_storage_providers": {
    s3: {
      config_fields: [
        text("bucket"),
        text("prefix"),
        text("endpoint_url", "url"),
        text("region"),
        text("addressing_style"),
        text("access_key", "password"),
        text("secret_key", "password"),
      ],
      row_fields: [],
    },
  },
  "/tts_providers": {
    openai: {
      config_fields: [text("url", "url"), "api_key"],
      row_fields: [text("default_model"), text("default_voice")],
      limits: true,
    },
  },
  "/stt_providers": {
    openai: {
      config_fields: [text("url", "url"), "api_key"],
      row_fields: [text("default_model")],
      limits: true,
    },
  },
};

// ---- one stored row per kind of form, every field set ----------------------

const LIMITS: Full<Schemas["Limits"]> = {
  max_concurrency: 3,
  request_timeout_seconds: 120,
  connect_timeout_seconds: 11,
  total_timeout_seconds: 600,
  max_retries: 5,
  retry_backoff_seconds: 2,
  retry_backoff_max_seconds: 20,
};

const PROBE = {
  last_probe_at: "2030-01-01T00:00:00Z",
  last_probe_ok: false,
  last_error: "boom",
};

const OPENROUTER: Full<Schemas["LLMProvider"]> = {
  id: "llm-router",
  access: ACCESS,
  provider: "openrouter",
  config: { api_key: MASK, app_name: "my-app", app_url: "https://a.example" },
  limits: LIMITS,
  ...PROBE,
  secret_referrer: "user-1",
};

const RESPONSES: Full<Schemas["LLMProvider"]> = {
  ...OPENROUTER,
  id: "llm-resp",
  provider: "openresponses",
  config: { url: "https://llm.example/v1", api_key: MASK, flavor: "vllm" },
};

const CODEX: Full<Schemas["LLMProvider"]> = {
  ...OPENROUTER,
  id: "rt-codex",
  provider: "codex",
  config: {
    binary_path: "/opt/codex",
    codex_home: "/srv/codex",
    pass_env: ["HTTPS_PROXY", "NO_PROXY"],
  },
};

const EMBEDDING: Full<Schemas["EmbeddingProvider"]> = {
  id: "emb-1",
  access: ACCESS,
  provider: "openai",
  models: [{ name: "embed-a" }, { name: "embed-b" }],
  config: { url: "https://e.example/v1", api_key: MASK, flavor: "other" },
  limits: LIMITS,
  secret_referrer: "user-1",
};

const CROSS: Full<Schemas["CrossEncoderProvider"]> = {
  id: "ce-1",
  access: ACCESS,
  provider: "huggingface",
  models: [{ name: "BAAI/reranker", max_pair_length: 777 }],
  config: { token: MASK },
  limits: LIMITS,
  secret_referrer: "user-1",
};

const PGVECTOR: Full<Schemas["SemanticSearchProvider"]> = {
  id: "ssp-pg",
  access: ACCESS,
  provider: "pgvector",
  config: {
    hostname: "db.internal",
    port: 6543,
    username: "primer",
    password: MASK,
    database: "vectors",
    db_schema: "search",
    pool: {
      min_size: 2,
      max_size: 9,
      acquire_timeout: 7,
      max_idle: 60,
      max_lifetime: 500,
      tcp_keepalive_idle_seconds: 30,
      tcp_keepalive_interval_seconds: 8,
      tcp_keepalive_count: 3,
    },
    distance_metric: "ip",
    hnsw_m: 24,
    hnsw_ef_construction: 100,
    hnsw_ef_search: 80,
    reindex_cron: "0 3 * * *",
    use_halfvec: true,
  },
  secret_referrer: "user-1",
};

const LANCE: Full<Schemas["SemanticSearchProvider"]> = {
  id: "ssp-lance",
  access: ACCESS,
  provider: "lance",
  config: {
    path: "/var/lib/lance",
    distance_metric: "l2",
    hnsw_m: 24,
    hnsw_ef_construction: 100,
    hnsw_ef_search: 80,
    index_min_rows: 900,
  },
  secret_referrer: "user-1",
};

const LOCAL_WS: Full<Schemas["WorkspaceProvider"]> = {
  id: "ws-local",
  access: ACCESS,
  provider: "local",
  config: { kind: "local", root_path: "/srv/workspaces" },
  secret_referrer: "user-1",
};

const DOCKER_WS: Full<Schemas["WorkspaceProvider"]> = {
  ...LOCAL_WS,
  id: "ws-docker",
  provider: "container",
  config: {
    kind: "container",
    runtime: "podman",
    connection: { kind: "socket", socket_path: "/run/podman.sock" },
    reachability: { kind: "host_port", bind_host: "127.0.0.1" },
    image_pull_secrets: ["regcred"],
  },
};

const KUBE_WS: Full<Schemas["WorkspaceProvider"]> = {
  ...LOCAL_WS,
  id: "ws-kube",
  provider: "kubernetes",
  config: {
    kind: "kubernetes",
    variant: "system",
    connection: { kind: "kubeconfig", path: "/home/op/kube", context: "lab" },
    namespace: "workspaces",
    reachability: { kind: "in_cluster" },
    image_pull_secrets: ["regcred"],
    default_deny_egress: true,
  },
};

const REMOTE_WS: Full<Schemas["WorkspaceProvider"]> = {
  ...LOCAL_WS,
  id: "ws-remote",
  provider: "remote",
  config: { kind: "remote", machine_name: "office-pc" },
};

const WEB_SEARCH: Full<Schemas["WebSearchProvider"]> = {
  id: "search-1",
  provider_type: "tavily",
  config: { type: "tavily", api_key: MASK },
  secret_referrer: "user-1",
};

const WEB_FETCH: Full<Schemas["WebFetchProvider"]> = {
  id: "fetch-1",
  provider_type: "jina",
  config: { type: "jina", api_key: MASK },
  secret_referrer: "user-1",
};

const SLACK: Full<Schemas["ChannelProvider"]> = {
  id: "slack-1",
  access: ACCESS,
  provider: "slack",
  config: { app_token: MASK, bot_token: MASK, signing_secret: MASK },
  secret_referrer: "user-1",
};

const TELEGRAM: Full<Schemas["ChannelProvider"]> = {
  ...SLACK,
  id: "tg-1",
  provider: "telegram",
  config: { bot_token: MASK, poll_timeout_seconds: 41 },
};

const DISCORD: Full<Schemas["ChannelProvider"]> = {
  ...SLACK,
  id: "discord-1",
  provider: "discord",
  config: { bot_token: MASK, enable_dms: true },
};

const S3: Full<Schemas["ArtifactStorageProvider"]> = {
  id: "art-s3",
  provider: "s3",
  config: {
    bucket: "artifacts",
    prefix: "primer/",
    endpoint_url: "https://s3.example",
    region: "eu-west-1",
    addressing_style: "path",
    access_key: MASK,
    secret_key: MASK,
  },
  secret_referrer: "user-1",
};

const TTS: Full<Schemas["TextToSpeechProvider"]> = {
  id: "tts-1",
  provider: "openai",
  default_model: "tts-1",
  default_voice: "alloy",
  config: { url: "https://v.example/v1", api_key: MASK },
  limits: LIMITS,
  secret_referrer: "user-1",
};

const STT: Full<Schemas["SpeechToTextProvider"]> = {
  id: "stt-1",
  provider: "openai",
  default_model: "whisper-1",
  config: { url: "https://v.example/v1", api_key: MASK },
  limits: LIMITS,
  secret_referrer: "user-1",
};

interface Case {
  tab: string;
  base: string;
  row: { id?: string | null };
}

const at = (tab: string, base: string, row: Case["row"]): Case => ({
  tab,
  base,
  row,
});

const llm = (row: Case["row"]) => at("LLM", "/llm_providers", row);
const runtime = (row: Case["row"]) =>
  at("Agent Runtimes", "/llm_providers", row);
const ssp = (row: Case["row"]) => at("Semantic Search", "/ssp", row);
const workspace = (row: Case["row"]) =>
  at("Workspace", "/workspace_providers", row);
const channel = (row: Case["row"]) => at("Channels", "/channel_providers", row);

const CASES = [
  llm(OPENROUTER),
  llm(RESPONSES),
  runtime(CODEX),
  at("Embedding", "/embedding_providers", EMBEDDING),
  at("Cross Encoder", "/cross_encoder_providers", CROSS),
  ssp(PGVECTOR),
  ssp(LANCE),
  workspace(LOCAL_WS),
  workspace(DOCKER_WS),
  workspace(KUBE_WS),
  workspace(REMOTE_WS),
  at("Web Search", "/web_search_providers", WEB_SEARCH),
  at("Web Fetch", "/web_fetch_providers", WEB_FETCH),
  channel(SLACK),
  channel(TELEGRAM),
  channel(DISCORD),
  at("Artifact Storage", "/artifact_storage_providers", S3),
  at("TTS", "/tts_providers", TTS),
  at("ASR", "/stt_providers", STT),
];

// ---- driving the page -----------------------------------------------------

beforeEach(() => vi.clearAllMocks());

// `served` answers each read of the one row, in order; the last one repeats.
function serve({ base, row }: Case, served: object[] = [row]) {
  let reads = 0;
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path.startsWith("/capabilities")) {
      return { version: "1", extras: {}, speech: {} };
    }
    if (path === `${base}/_types`) return TYPES[base];
    if (path === `${base}/${row.id}`) {
      return served[Math.min(reads++, served.length - 1)];
    }
    if (path.startsWith(`${base}?`)) {
      return { kind: "offset", offset: 0, length: 1, total: 1, items: [row] };
    }
    return { items: [], total: 0 };
  });
  vi.mocked(apiPut).mockResolvedValue(row);
}

async function open(c: Case, served?: object[]) {
  serve(c, served);
  renderPage(<ProvidersPage />, "providers", "/platform/providers");
  await userEvent.click(screen.getByRole("tab", { name: c.tab }));
  await userEvent.click(await screen.findByLabelText(`Edit ${c.row.id}`));
  await waitFor(() => {
    expect(screen.getByPlaceholderText("auto")).toHaveValue(c.row.id);
    expect(saveButton()).toBeEnabled();
  });
}

const saveButton = () => screen.getByRole("button", { name: /save changes/i });
const save = () => userEvent.click(saveButton());

async function sentBody(c: Case) {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe(`${c.base}/${c.row.id}`);
  return body;
}

async function retype(label: string, value: string) {
  const field = screen.getByLabelText(label);
  await userEvent.clear(field);
  if (value !== "") await userEvent.type(field, value);
}

const pane = () => screen.getByLabelText("Backend-specific options (JSON)");
const toggle = () => screen.getByRole("button", { name: /advanced options/i });
const writePane = (value: string) =>
  fireEvent.change(pane(), { target: { value } });

describe("saving a provider keeps every setting", () => {
  it.each(CASES)("$row.id: saved untouched", async (c) => {
    await open(c);
    await save();
    expect(await sentBody(c)).toEqual(c.row);
  });

  it("changes only the field that was edited", async () => {
    await open(llm(OPENROUTER));
    await retype("App name", "renamed");
    await retype("Max concurrency", "8");
    await save();
    expect(await sentBody(llm(OPENROUTER))).toEqual({
      ...OPENROUTER,
      config: { ...OPENROUTER.config, app_name: "renamed" },
      limits: { ...LIMITS, max_concurrency: 8 },
    });
  });

  it("clears a field the person emptied", async () => {
    await open(llm(OPENROUTER));
    await userEvent.clear(screen.getByLabelText("App name"));
    await userEvent.clear(screen.getByLabelText("Connect timeout"));
    await save();
    const { app_name: _name, ...config } = OPENROUTER.config as {
      app_name?: string;
    };
    const { connect_timeout_seconds: _connect, ...limits } = LIMITS;
    expect(await sentBody(llm(OPENROUTER))).toEqual({
      ...OPENROUTER,
      config,
      limits,
    });
  });

  it("sends a new secret as it was typed", async () => {
    await open(llm(OPENROUTER));
    await retype("API key", "sk-new");
    await save();
    expect(await sentBody(llm(OPENROUTER))).toEqual({
      ...OPENROUTER,
      config: { ...OPENROUTER.config, api_key: "sk-new" },
    });
  });

  it("shows the pass-through variables, and saves a change to them", async () => {
    await open(runtime(CODEX));
    const field = screen.getByLabelText("Pass-through variables");
    expect(field).toHaveValue("HTTPS_PROXY, NO_PROXY");
    await userEvent.type(field, ", HOME");
    await save();
    expect(await sentBody(runtime(CODEX))).toEqual({
      ...CODEX,
      config: {
        ...CODEX.config,
        pass_env: ["HTTPS_PROXY", "NO_PROXY", "HOME"],
      },
    });
  });

  it("removes the pass-through variables that were emptied", async () => {
    await open(runtime(CODEX));
    await userEvent.clear(screen.getByLabelText("Pass-through variables"));
    await save();
    const { pass_env: _env, ...config } = CODEX.config as {
      pass_env?: string[];
    };
    expect(await sentBody(runtime(CODEX))).toEqual({ ...CODEX, config });
  });

  it("keeps each model's own settings when a model is added", async () => {
    const c = at("Cross Encoder", "/cross_encoder_providers", CROSS);
    await open(c);
    await userEvent.type(screen.getByLabelText("models"), ", extra/model");
    await save();
    expect(await sentBody(c)).toEqual({
      ...CROSS,
      models: [...CROSS.models, { name: "extra/model" }],
    });
  });

  it.each([
    { c: channel(SLACK), key: "bot_token", value: "xoxb-new" },
    { c: ssp(PGVECTOR), key: "db_schema", value: "other" },
    { c: workspace(LOCAL_WS), key: "root_path", value: "/srv/other" },
  ])(
    "$c.row.id: saves what was changed in Advanced options",
    async ({ c, key, value }) => {
      await open(c);
      const shown = JSON.parse((pane() as HTMLTextAreaElement).value) as object;
      writePane(JSON.stringify({ ...shown, [key]: value }));
      await save();
      const row = c.row as Case["row"] & { config: object };
      expect(await sentBody(c)).toEqual({
        ...row,
        config: { ...row.config, [key]: value },
      });
    },
  );

  it("does not carry the old backend's settings to the one now picked", async () => {
    const row = {
      ...CODEX,
      config: { binary_path: "/opt/x", codex_home: null, pass_env: [] },
    };
    await open(runtime(row));
    await userEvent.click(
      screen.getByRole("combobox", { name: "Provider backend" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: "claude_code" }),
    );
    await save();
    expect(await sentBody(runtime(row))).toEqual({
      ...row,
      provider: "claude_code",
      config: { binary_path: "/opt/x" },
    });
  });

  it("is not refused because the platform probed the provider", async () => {
    const probed = { ...OPENROUTER, last_probe_at: "2030-02-02T00:00:00Z" };
    await open(llm(OPENROUTER), [OPENROUTER, probed]);
    await save();
    expect(await sentBody(llm(OPENROUTER))).toEqual(probed);
  });

  it("is refused when somebody changed it, then applies on top", async () => {
    const theirs = {
      ...OPENROUTER,
      config: { ...OPENROUTER.config, app_url: "https://theirs.example" },
    };
    await open(llm(OPENROUTER), [OPENROUTER, theirs]);
    await retype("App name", "mine");
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "changed since you opened it",
    );
    expect(apiPut).not.toHaveBeenCalled();
    expect(screen.getByLabelText("App name")).toHaveValue("mine");
    await save();
    expect(await sentBody(llm(OPENROUTER))).toEqual({
      ...theirs,
      config: { ...theirs.config, app_name: "mine" },
    });
  });
});

describe("bad JSON in Advanced options", () => {
  it.each([llm(OPENROUTER), channel(SLACK), workspace(DOCKER_WS)])(
    "$row.id: refuses the save and shows why, with the section closed",
    async (c) => {
      await open(c);
      if (toggle().getAttribute("aria-expanded") !== "true") {
        await userEvent.click(toggle());
      }
      writePane('{"oops":');
      await userEvent.click(toggle());
      await save();
      expect(await screen.findByRole("alert")).toHaveTextContent(BAD_JSON);
      expect(toggle()).toHaveAttribute("aria-expanded", "true");
      expect(pane()).toHaveValue('{"oops":');
      expect(apiPut).not.toHaveBeenCalled();
    },
  );

  it("refuses a new provider too", async () => {
    serve(llm(OPENROUTER));
    renderPage(<ProvidersPage />, "providers", "/platform/providers");
    await userEvent.click(screen.getByRole("button", { name: /new llm/i }));
    await userEvent.click(toggle());
    writePane("[1]");
    await userEvent.click(screen.getByRole("button", { name: /^register$/i }));
    expect(await screen.findByText(BAD_JSON)).toBeInTheDocument();
    expect(apiPost).not.toHaveBeenCalled();
  });
});
