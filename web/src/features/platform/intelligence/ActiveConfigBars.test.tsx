import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ActiveObjectStoreBar } from "./ActiveConfigBars";
import { apiGet, apiPut } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPut: vi.fn(),
}));

const mockedGet = vi.mocked(apiGet);
const mockedPut = vi.mocked(apiPut);

const PROBLEM = {
  id: "object-store-local:host-1:started_empty",
  store_id: "object-store-local",
  host: "host-1",
  problem: "started_empty",
  detail: "its folder was missing or empty, so primer started an empty one",
};
const WAITING = /attachments stay in the database until you save a store/;

let role: string;
let chosen: boolean;
let health: () => Promise<unknown>;

function renderBar() {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ActiveObjectStoreBar providers={[{ id: "object-store-local" }]} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  role = "admin";
  chosen = false;
  health = async () => [PROBLEM];
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/auth/status") return { role };
    if (path === "/object_store_health") return health();
    return { provider_id: "object-store-local", chosen };
  });
  mockedPut.mockImplementation(async () => {
    chosen = true;
    return {};
  });
});

describe("ActiveObjectStoreBar", () => {
  it("says what an unpicked store means until an admin saves it", async () => {
    renderBar();
    expect(await screen.findByText(WAITING)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(mockedPut).toHaveBeenCalledWith("/object_store_active_config", {
      provider_id: "object-store-local",
    });
    await waitFor(() =>
      expect(screen.queryByText(WAITING)).not.toBeInTheDocument(),
    );
  });

  it("shows an admin which machine has a problem with which store", async () => {
    renderBar();
    expect(
      await screen.findByText("object-store-local on host-1"),
    ).toBeInTheDocument();
    expect(screen.getByText(PROBLEM.detail)).toBeInTheDocument();
  });

  it("says when the problems could not be read", async () => {
    health = async () => {
      throw new Error("down");
    };
    renderBar();
    expect(
      await screen.findByText(/Could not check the object stores/),
    ).toBeInTheDocument();
  });

  it("does not ask for the problems as a plain user", async () => {
    role = "user";
    renderBar();
    expect(await screen.findByText(WAITING)).toBeInTheDocument();
    expect(mockedGet).toHaveBeenCalledWith("/auth/status", expect.anything());
    expect(mockedGet).not.toHaveBeenCalledWith(
      "/object_store_health",
      expect.anything(),
    );
  });
});
