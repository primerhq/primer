import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { apiGet, apiPut } from "@/api/client";
import { useToastStore } from "@/components/ui";
import type { AccessView, ArtifactInfo } from "@/api/types";
import { AccessForm } from "./AccessForm";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPut: vi.fn() };
});

vi.mock("@/features/auth/useAuth", () => ({
  useAuth: () => ({ username: "ann", isAdmin: false }),
}));

const asking = (over: Partial<ArtifactInfo> = {}): ArtifactInfo => ({
  id: "page-1",
  title: "Weekly sales",
  description: "",
  slug: "weekly-sales",
  visibility: "restricted",
  may: "owner",
  created_at: "2026-05-31T09:00:00Z",
  updated_at: "2026-05-31T09:00:00Z",
  preview_url: "/a/_draft/page-1",
  asks_public: null,
  ...over,
});

const sharing = (over: Partial<AccessView> = {}): AccessView => ({
  owners: [{ id: "user-ann", username: "ann" }],
  grants: [],
  public: false,
  public_tools: [],
  rev: 4,
  your_level: "owner",
  ...over,
});

function show(page: ArtifactInfo = asking(), access = sharing()) {
  vi.mocked(apiGet).mockImplementation(((path: string) => {
    if (path.endsWith("/access")) return access;
    if (path.startsWith("/users/lookup?q="))
      return [
        { id: "user-ann", username: "ann" },
        { id: "user-bob", username: "bob" },
      ];
    return {};
  }) as unknown as typeof apiGet);
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <AccessForm page={page} />
    </QueryClientProvider>,
  );
  return screen.findByRole("list", { name: "People" });
}

const messages = () =>
  useToastStore.getState().toasts.map((toast) => toast.message);

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiPut).mockReset().mockResolvedValue({});
  useToastStore.setState({ toasts: [] });
});

describe("AccessForm", () => {
  it.each([
    ["Everybody signed in", "authenticated"],
    ["Anybody on the internet", "public"],
  ])("clicking %s saves visibility %s", async (words, visibility) => {
    await show();

    await userEvent.click(
      screen.getByRole("radio", { name: new RegExp(`^${words}`) }),
    );

    expect(apiPut).toHaveBeenCalledWith("/artifacts/page-1/visibility", {
      visibility,
    });
  });

  it("the asked choice is marked and waits for the yes", async () => {
    await show(asking({ asks_public: { at: "2026-05-31T09:00:00Z" } }));

    expect(
      screen.getByRole("radio", { name: /^Anybody on the internet/ }),
    ).toBeChecked();
    expect(screen.getByText(/Waiting for your yes above/)).toBeInTheDocument();
  });

  it("finds a person and gives them read", async () => {
    await show();

    await userEvent.type(screen.getByLabelText("Share with"), "bo");

    expect(
      await screen.findByRole("button", { name: "bob" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "ann" }),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "bob" }));

    expect(apiPut).toHaveBeenCalledWith(
      "/artifacts/page-1/access",
      expect.objectContaining({
        owners: ["user-ann"],
        grants: { "user-bob": "read" },
        public: false,
        public_tools: [],
        rev: 4,
      }),
    );
  });

  it("Remove drops the grant and keeps the owners", async () => {
    await show(
      asking(),
      sharing({
        grants: [{ user: { id: "user-bob", username: "bob" }, level: "full" }],
      }),
    );

    await userEvent.click(screen.getByRole("button", { name: "Remove bob" }));

    expect(apiPut).toHaveBeenCalledWith(
      "/artifacts/page-1/access",
      expect.objectContaining({ owners: ["user-ann"], grants: {} }),
    );
  });

  it("picking a new level for bob saves the grant on it", async () => {
    await show(
      asking(),
      sharing({
        grants: [{ user: { id: "user-bob", username: "bob" }, level: "full" }],
      }),
    );

    await userEvent.click(
      screen.getByRole("combobox", { name: "What bob may do" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: "Can open it" }),
    );

    expect(apiPut).toHaveBeenCalledWith(
      "/artifacts/page-1/access",
      expect.objectContaining({ grants: { "user-bob": "read" } }),
    );
  });

  it("the only owner cannot be removed or lowered", async () => {
    await show();

    expect(
      screen.queryByRole("button", { name: "Remove ann" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "What ann may do" }),
    ).toBeDisabled();
  });

  it("giving away asks first", async () => {
    await show(
      asking(),
      sharing({
        owners: [
          { id: "user-ann", username: "ann" },
          { id: "user-zoe", username: "zoe" },
        ],
      }),
    );

    await userEvent.click(screen.getByRole("button", { name: "Remove ann" }));

    await screen.findByRole("dialog");
    expect(apiPut).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Give it away" }));

    await waitFor(() =>
      expect(apiPut).toHaveBeenCalledWith(
        "/artifacts/page-1/access",
        expect.objectContaining({ owners: ["user-zoe"] }),
      ),
    );
    await waitFor(() => expect(messages()).toEqual(["Saved"]));
  });
});
