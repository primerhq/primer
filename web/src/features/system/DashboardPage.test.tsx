import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { DashboardPage } from "./DashboardPage";
import { apiGet, apiPost, ApiError } from "@/api/client";
import { useToastStore } from "@/components/ui";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

// What the health answer says about its connections.
let postQuantum = true;

// What GET /setup/protection answers.
let protection: Record<string, unknown> = {};

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/system/dashboard"]}>
        <Routes>
          <Route path="/system/dashboard" element={<DashboardPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  useToastStore.setState({ toasts: [] });
  protection = {};
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/auth/status")) {
      return {
        has_user: true,
        authenticated: true,
        role: "admin",
        username: "admin",
        sign_in_method: "session",
      };
    }
    if (path.startsWith("/health")) {
      return {
        status: "ok",
        version: "1.0.1",
        post_quantum_tls: postQuantum,
        worker_pool: { in_flight: 0, capacity: 8 },
      };
    }
    if (path.startsWith("/workers")) {
      return {
        items: [
          {
            id: "wrk-test",
            host: "host-1",
            pid: 4242,
            label: "test-worker",
            capacity: 8,
            status: "active",
            in_flight: 2,
            last_heartbeat: new Date().toISOString(),
          },
        ],
      };
    }
    if (path.startsWith("/yields/pending")) {
      return { items: [{ kind: "approval" }], total: 1 };
    }
    if (path.startsWith("/setup/state")) {
      return { complete: true, missing: [], predicates: [] };
    }
    if (path.startsWith("/setup/protection")) {
      return protection;
    }
    return {};
  });
  mockedPost.mockResolvedValue({});
});

describe("DashboardPage", () => {
  it("renders the four stat cards", async () => {
    renderPage();
    expect(await screen.findByText("Server status")).toBeInTheDocument();
    expect(screen.getByText("Active sessions")).toBeInTheDocument();
    expect(screen.getByText("Online workers")).toBeInTheDocument();
    expect(screen.getByText("Pending approvals")).toBeInTheDocument();
    // The values land asynchronously: the server status resolves to ok, and
    // the active-sessions card eventually holds a number.
    expect(await screen.findByText("ok")).toBeInTheDocument();
    await waitFor(() => {
      const activeCard = screen.getByText("Active sessions").parentElement;
      expect(activeCard?.textContent).toMatch(/\d+/);
    });
  });

  it.each([
    [true, /offers a post-quantum key exchange/],
    [false, /no post-quantum key exchange: .* older than 3\.5/],
  ])("says what connections offer when it is %s", async (offered, text) => {
    postQuantum = offered;
    renderPage();
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it("renders the worker fleet", async () => {
    renderPage();
    expect(await screen.findByText("test-worker")).toBeInTheDocument();
    expect(screen.getByText("active")).toBeInTheDocument();
    expect(screen.getByText("Drain")).toBeInTheDocument();
  });

  it("shows every link's protection state", async () => {
    protection = {
      links: [
        { name: "postgres", kind: "postgres", encrypted: true, verified: true },
        { name: "docker", kind: "docker", encrypted: true, verified: false },
        {
          name: "postgres-replica",
          kind: "postgres",
          encrypted: false,
          verified: false,
        },
        {
          name: "docker-cache",
          kind: "docker",
          encrypted: null,
          verified: false,
        },
      ],
    };
    renderPage();
    expect(await screen.findByText("Protection")).toBeInTheDocument();
    expect(
      screen.getByText("Encrypted, certificate checked"),
    ).toBeInTheDocument();
    expect(screen.getByText("Encrypted")).toBeInTheDocument();
    expect(screen.getByText("Not encrypted")).toBeInTheDocument();
    expect(screen.getByText("Not known")).toBeInTheDocument();
  });

  it.each([
    [{ encrypted: true, old_key_can_go: false }, "Encrypted", false],
    [{ encrypted: true, old_key_can_go: true }, "Encrypted", true],
    [{ encrypted: false, old_key_can_go: false }, "Not encrypted", false],
  ])(
    "says how the stored secrets are kept: %j",
    async (kept, badge, oldKey) => {
      protection = { links: [], stored_secrets: kept };
      renderPage();
      const row = (await screen.findByText("Stored secrets")).closest("li");
      expect(row).toHaveTextContent(badge);
      expect(row?.textContent?.includes("old encryption key")).toBe(oldKey);
    },
  );

  it("never draws the card, nor asks the endpoint, for a person who is no admin", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.startsWith("/auth/status")) {
        return {
          has_user: true,
          authenticated: true,
          role: "user",
          username: "ann",
          sign_in_method: "session",
        };
      }
      return {};
    });
    renderPage();
    expect(await screen.findByText("Server status")).toBeInTheDocument();
    const asked = mockedGet.mock.calls.map(([path]) => path);
    expect(asked.some((p) => p.startsWith("/setup/protection"))).toBe(false);
    expect(screen.queryByText("Protection")).not.toBeInTheDocument();
  });

  it("draws no card when the answer carries nothing", async () => {
    protection = {};
    renderPage();
    expect(await screen.findByText("Server status")).toBeInTheDocument();
    await waitFor(() => {
      const asked = mockedGet.mock.calls.map(([path]) => path);
      expect(asked.some((p) => p.startsWith("/setup/protection"))).toBe(true);
    });
    expect(screen.queryByText("Protection")).not.toBeInTheDocument();
  });

  it("emits an error toast with requestId when Drain fails", async () => {
    mockedPost.mockImplementation(async (path: string) => {
      if (path.includes("/drain")) {
        throw new ApiError({
          status: 500,
          extensions: { request_id: "req-abc123", message: "drain failed" },
        });
      }
      return {};
    });
    renderPage();
    const drainButton = await screen.findByRole("button", {
      name: /^drain$/i,
    });
    await userEvent.click(drainButton);
    await waitFor(() => {
      const toasts = useToastStore.getState().toasts;
      const errorToast = toasts.find((t) => t.tone === "error");
      expect(errorToast).toBeDefined();
      expect(errorToast?.requestId).toBe("req-abc123");
    });
  });
});
