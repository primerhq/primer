import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiGet, ApiError } from "@/api/client";
import { invalidateQueriesForEvent } from "@/api/event-stream";
import { ProfilesPage } from "./ProfilesPage";
import { renderPage } from "../shared/save-test-kit";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
}));

const DISCOVERY = "/llm_providers/prov-1/discovered_models";
const PROVIDERS = "/llm_providers?limit=200";

function serve(discovery: () => Promise<unknown>) {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === DISCOVERY) return discovery();
    if (path === PROVIDERS) return { items: [{ id: "prov-1" }] };
    return { items: [], total: 0 };
  });
}

const asked = (path: string) =>
  vi.mocked(apiGet).mock.calls.filter(([called]) => called === path).length;

async function pickTheProvider() {
  const view = renderPage(<ProfilesPage />, "profiles", "/platform/profiles");
  const [create] = await screen.findAllByRole("button", {
    name: "New profile",
  });
  await userEvent.click(create as HTMLElement);
  await userEvent.click(screen.getByRole("combobox", { name: "Provider" }));
  await userEvent.click(await screen.findByRole("option", { name: "prov-1" }));
  return view;
}

beforeEach(() => vi.clearAllMocks());

describe("the models a new profile's provider reports", () => {
  it("draws the names, and a click fills the model field", async () => {
    serve(async () => ({
      models: [
        { name: "haiku", display_name: "haiku" },
        { name: "claude-opus-4-8", display_name: "Opus 4.8" },
      ],
    }));
    await pickTheProvider();
    const full = await screen.findByRole("button", { name: "claude-opus-4-8" });
    // The hover text says more than the name does, or nothing.
    expect(full).toHaveAttribute("title", "Opus 4.8");
    expect(screen.getByRole("button", { name: "haiku" })).not.toHaveAttribute(
      "title",
    );
    await userEvent.click(full);
    expect(screen.getByPlaceholderText("gpt-4o-mini")).toHaveValue(
      "claude-opus-4-8",
    );
  });

  it("fills the window a model reports, and keeps a typed one otherwise", async () => {
    serve(async () => ({
      models: [{ name: "big", context_length: 200000 }, { name: "quiet" }],
    }));
    await pickTheProvider();
    const size = screen.getByRole("spinbutton", { name: /context window/i });
    await userEvent.click(await screen.findByRole("button", { name: "big" }));
    expect(size).toHaveValue(200000);
    await userEvent.clear(size);
    await userEvent.type(size, "8000");
    await userEvent.click(screen.getByRole("button", { name: "quiet" }));
    expect(size).toHaveValue(8000);
    expect(screen.getByPlaceholderText("gpt-4o-mini")).toHaveValue("quiet");
    // A window a click filled in is that model's, and leaves with it.
    await userEvent.click(screen.getByRole("button", { name: "big" }));
    await userEvent.click(screen.getByRole("button", { name: "quiet" }));
    expect(size).toHaveValue(null);
  });

  it("shows the server's reason when discovery is refused", async () => {
    serve(async () => {
      throw new ApiError({
        status: 400,
        title: "Bad Request",
        detail: "claude CLI on host-1: not logged in",
      });
    });
    await pickTheProvider();
    expect(await screen.findByRole("alert")).toHaveTextContent("not logged in");
  });

  // The probe stamps the provider, which announces llm_provider.updated: asking
  // again on that would never end.
  it("is not asked again when the provider is announced as updated", async () => {
    serve(async () => ({ models: [{ name: "opus" }] }));
    const { client } = await pickTheProvider();
    await screen.findByRole("button", { name: "opus" });
    act(() => {
      invalidateQueriesForEvent(client, {
        id: 1,
        event_type: "llm_provider.updated",
      });
    });
    // The provider list is read again, so the event did arrive.
    await waitFor(() => expect(asked(PROVIDERS)).toBe(2));
    expect(asked(DISCOVERY)).toBe(1);
  });
});
