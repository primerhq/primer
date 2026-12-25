import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiGet, apiPut } from "@/api/client";
import { TriggersPage } from "./TriggersPage";
import { renderPage, type Full, type Schemas } from "../shared/save-test-kit";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

// The settings the form does not show are set to something other than the default.
const CONFIG: Full<Schemas["WebhookTriggerConfig"]> = {
  kind: "webhook",
  token: "0123456789abcdef0123456789abcdef",
  hmac_secret: "**********",
  interactive: true,
  wait_timeout_seconds: 300,
  legacy_body_hmac: false,
};
const TRIGGER = {
  id: "tr-1",
  slug: "deploys",
  name: "Deploys",
  description: "From the build server",
  enabled: true,
  config: CONFIG,
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(apiGet).mockResolvedValue({ items: [TRIGGER], total: 1 });
  vi.mocked(apiPut).mockResolvedValue(TRIGGER);
});

async function saveAfter(edit: () => Promise<void>) {
  renderPage(<TriggersPage />, "triggers", "/platform/triggers");
  await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
  await screen.findByDisplayValue("Deploys");
  await edit();
  await userEvent.click(screen.getByRole("button", { name: /save changes/i }));
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe("/triggers/tr-1");
  return body as { name: string; config: Record<string, unknown> };
}

describe("saving a webhook trigger keeps every setting", () => {
  it("keeps the secret, the signature rule and the hold time when it is renamed", async () => {
    const body = await saveAfter(() =>
      userEvent.type(screen.getByDisplayValue("Deploys"), " 2"),
    );
    expect(body.name).toBe("Deploys 2");
    expect(body.config).toEqual({ ...CONFIG, token: "" });
  });

  it("sends a new secret when one is typed", async () => {
    const body = await saveAfter(() =>
      userEvent.type(screen.getByLabelText(/hmac secret/i), "new-value"),
    );
    expect(body.config).toEqual({
      ...CONFIG,
      token: "",
      hmac_secret: "new-value",
    });
  });
});
