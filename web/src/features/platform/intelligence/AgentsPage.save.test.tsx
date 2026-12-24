import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApiError, apiGet, apiPost, apiPut } from "@/api/client";
import { AgentsPage } from "./AgentsPage";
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

const AGENT: Full<Schemas["Agent"]> = {
  id: "agent-full",
  description: "Support agent",
  access: ACCESS,
  default_priority: 7,
  model: { profile_id: "prof-1" },
  temperature: 0.4,
  max_tool_turns: 12,
  reasoning_only_retries: 5,
  max_turn_seconds: 600,
  turn_continuation_steps: 2,
  max_output_tokens: 4096,
  tools: ["search__find"],
  system_prompt: ["You help people.", "Be brief."],
  compaction_prompt: ["Keep the sources."],
  compaction_tool_access: true,
  compaction_trigger_ratio: 0.7,
  soft_compaction: { trigger_ratio: 0.5 },
  compaction_prune_per_output_tokens: 1000,
  compaction_prune_total_threshold: 5000,
  allow_external_tools: true,
  use_workspace_instructions: false,
  response_format: { type: "object" },
  tts_voice: "alloy",
};

let stored: () => Promise<unknown>;

beforeEach(() => {
  vi.clearAllMocks();
  stored = async () => AGENT;
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/agents/agent-full") return stored();
    if (path.startsWith("/tools")) {
      return {
        items: [{ id: "search", tools: [{ scoped_id: "search__find" }] }],
      };
    }
    return { items: [] };
  });
  vi.mocked(apiPost).mockResolvedValue({ items: [] });
  vi.mocked(apiPut).mockResolvedValue(AGENT);
});

async function open() {
  renderPage(<AgentsPage />, "agents", "/platform/agents/agent-full");
  return screen.findByDisplayValue("Support agent");
}

const save = () =>
  userEvent.click(screen.getByRole("button", { name: /save changes/i }));

async function sentBody() {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe("/agents/agent-full");
  return body;
}

describe("saving an agent keeps every setting", () => {
  it("sends the row as it was when nothing changed", async () => {
    await open();
    await save();
    expect(await sentBody()).toEqual(AGENT);
  });

  it("changes only the field that was edited", async () => {
    const description = await open();
    await userEvent.clear(description);
    await userEvent.type(description, "New words");
    await save();
    expect(await sentBody()).toEqual({ ...AGENT, description: "New words" });
  });

  it("clears a field the person emptied", async () => {
    await open();
    await userEvent.clear(screen.getByDisplayValue("12"));
    await userEvent.click(screen.getByRole("button", { name: "search__find" }));
    await save();
    expect(await sentBody()).toEqual({
      ...AGENT,
      max_tool_turns: null,
      tools: [],
    });
  });
});

describe("saving an agent that changed underneath", () => {
  it("says so, keeps the typing, and applies it to the new row on the next save", async () => {
    const description = await open();
    await userEvent.clear(description);
    await userEvent.type(description, "Mine");
    stored = async () => ({ ...AGENT, temperature: 0.9 });
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /changed since/i,
    );
    expect(apiPut).not.toHaveBeenCalled();
    expect(description).toHaveValue("Mine");
    await save();
    expect(await sentBody()).toEqual({
      ...AGENT,
      temperature: 0.9,
      description: "Mine",
    });
  });

  it("says a deleted agent is gone and keeps the typing", async () => {
    const description = await open();
    await userEvent.type(description, " edited");
    stored = async () => {
      throw new ApiError({ status: 404, title: "Not Found" });
    };
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /no longer exists/i,
    );
    expect(apiPut).not.toHaveBeenCalled();
    expect(description).toHaveValue("Support agent edited");
  });
});
