import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { ToolsetsPage } from "./ToolsetsPage";
import { renderPage } from "../shared/save-test-kit";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

// The sign-in panel shows for an existing HTTP toolset, so the row needs a transport.
const ROW = {
  id: "kb",
  provider: "mcp",
  config: { transport: "http", config: { url: "https://mcp.example.com/mcp" } },
};

async function openPanel(state: string, search = "", readable = true) {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/toolsets/kb") {
      if (readable) return ROW;
      throw new ApiError({ status: 404, title: "Not found" });
    }
    if (path === "/toolsets/kb/oauth/status") return { state };
    return { items: [], tools: [] };
  });
  renderPage(<ToolsetsPage />, "toolsets", `/platform/toolsets/kb${search}`);
  await screen.findByTestId("oauth-panel");
}

beforeEach(() => vi.clearAllMocks());

describe("the sign-in panel of a toolset", () => {
  it("says a declined sign-in was declined on the provider's page", async () => {
    await openPanel("needs_sign_in", "?sign_in_error=access_denied");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The sign-in was declined on the provider's page.",
    );
  });

  it("says a code it does not know did not work", async () => {
    await openPanel("needs_sign_in", "?sign_in_error=__proto__");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The sign-in did not work. Connect again.",
    );
  });

  it("says why to a person who may not read the toolset's settings", async () => {
    await openPanel("needs_sign_in", "?sign_in_error=access_denied", false);
    expect(screen.getByRole("alert")).toHaveTextContent("was declined");
    expect(screen.getByRole("button", { name: "Connect" })).toBeVisible();
    expect(screen.queryByText("Transport")).toBeNull();
  });

  it("drops the old reason once the next sign-in is under way", async () => {
    vi.mocked(apiPost).mockResolvedValue({
      authorize_url: "https://auth.example/authorize",
    });
    vi.stubGlobal("open", vi.fn());
    await openPanel("needs_sign_in", "?sign_in_error=access_denied");
    await userEvent.click(screen.getByRole("button", { name: "Connect" }));
    await screen.findByRole("link", { name: "Open it again" });
    expect(screen.queryByRole("alert")).toBeNull();
    vi.unstubAllGlobals();
  });

  it("shows no alert when the sign-in is already done", async () => {
    await openPanel("connected", "?sign_in_error=access_denied");
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
