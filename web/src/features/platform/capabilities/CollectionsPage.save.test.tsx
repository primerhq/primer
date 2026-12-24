import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiGet, apiPut } from "@/api/client";
import { CollectionsPage } from "./CollectionsPage";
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

// `system` stays false: a system collection has no editable settings.
const COLLECTION: Full<Schemas["Collection"]> = {
  id: "col-full",
  description: "Runbooks",
  access: ACCESS,
  system: false,
  next_fire_at: "2026-12-30T00:00:00Z",
  search: {
    embedder: { provider_id: "emb-1", model: "embed-1" },
    vector_store_provider_id: "vec-1",
    cross_encoder: {
      provider_id: "ce-1",
      model: "rank-1",
      top_n: 4,
      batch_size: 8,
    },
    chunking: { max_chars: 900, overlap: 90 },
    state: "ready",
    error: "last run was slow",
  },
  source: {
    kind: "git",
    url: "https://example.com/docs.git",
    branch: "main",
    subdir: "docs",
    layout: "files",
    include: ["*.md"],
    secret_id: "secret-1",
    refresh_minutes: 30,
    writable: true,
    push_mode: "pull_request",
    reserved_prefixes: ["drafts"],
    state: {
      last_commit: "abc123",
      last_synced_at: "2026-12-29T00:00:00Z",
      status: "idle",
      error: "one file skipped",
      pending_changes: 2,
    },
  },
};

let stored: unknown;

beforeEach(() => {
  vi.clearAllMocks();
  stored = COLLECTION;
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/collections/col-full") return stored;
    if (path.endsWith("/search")) return { documents_total: 1, state: "ready" };
    if (path.includes("/documents")) {
      return { documents: [], next_after_path: null };
    }
    return { items: [], total: 0 };
  });
  vi.mocked(apiPut).mockResolvedValue(COLLECTION);
});

async function open() {
  renderPage(
    <CollectionsPage />,
    "collections",
    "/platform/collections/col-full",
  );
  await userEvent.click(await screen.findByRole("tab", { name: "Settings" }));
  return screen.findByDisplayValue("Runbooks");
}

const save = () =>
  userEvent.click(screen.getByRole("button", { name: /save changes/i }));

async function sentBody() {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe("/collections/col-full");
  return body;
}

describe("saving a collection keeps every setting", () => {
  it("sends the git source and the search settings back untouched", async () => {
    await open();
    await save();
    expect(await sentBody()).toEqual(COLLECTION);
  });

  it("changes only the field that was edited", async () => {
    const description = await open();
    await userEvent.type(description, " (team)");
    await save();
    expect(await sentBody()).toEqual({
      ...COLLECTION,
      description: "Runbooks (team)",
    });
  });

  it("clears a description the person emptied", async () => {
    const description = await open();
    await userEvent.clear(description);
    await save();
    expect(await sentBody()).toEqual({ ...COLLECTION, description: "" });
  });

  it("is not refused because a sync ran while the form was open", async () => {
    const description = await open();
    await userEvent.type(description, "!");
    const synced = {
      ...COLLECTION,
      next_fire_at: "2026-12-31T00:00:00Z",
      search: { ...COLLECTION.search, state: "indexing", error: null },
      source: {
        ...COLLECTION.source,
        state: { ...COLLECTION.source.state, last_commit: "def456" },
      },
    };
    stored = synced;
    await save();
    expect(await sentBody()).toEqual({ ...synced, description: "Runbooks!" });
  });
});
