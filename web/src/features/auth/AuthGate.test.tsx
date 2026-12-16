import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGate } from "./AuthGate";
import { useToastStore } from "@/components/ui";
import type { AuthStatus } from "@/api/types";

// The client's reads are the only thing the gate needs from the server.
vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

import { apiGet } from "@/api/client";

const mockedGet = vi.mocked(apiGet);

function fixture(over: Partial<AuthStatus> = {}): AuthStatus {
  return {
    has_user: true,
    authenticated: false,
    must_change_password: false,
    setup_complete: true,
    setup_missing: [],
    ...over,
  };
}

function renderGate(auth: AuthStatus) {
  mockedGet.mockImplementation(async (path: string) => {
    if (path === "/auth/status") return auth;
    if (path === "/auth/sso/providers") return [];
    if (path === "/capabilities")
      return {
        version: "test",
        extras: {},
        speech: { stt_configured: false, tts_configured: false },
      };
    throw new Error(`unexpected apiGet ${path}`);
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AuthGate>
        <p>console-ready</p>
      </AuthGate>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  useToastStore.setState({ toasts: [] });
});

describe("AuthGate", () => {
  it("renders the login screen when authenticated is false", async () => {
    renderGate(fixture({ authenticated: false }));
    expect(
      await screen.findByRole("heading", { name: "Sign in" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/username/i)).toBeInTheDocument();
  });

  it("renders the register screen when no user exists yet", async () => {
    renderGate(fixture({ has_user: false }));
    expect(
      await screen.findByText("Create your operator account"),
    ).toBeInTheDocument();
  });

  it("renders the change-password screen when must_change_password is set", async () => {
    renderGate(
      fixture({
        authenticated: true,
        role: "admin",
        must_change_password: true,
      }),
    );
    expect(await screen.findByText("Change your password")).toBeInTheDocument();
  });

  it("renders the restricted screen for a restricted role", async () => {
    renderGate(
      fixture({ authenticated: true, role: "restricted", username: "guest" }),
    );
    expect(
      await screen.findByText("Your access is being set up"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Log out" })).toBeInTheDocument();
  });

  it("renders children when the gate is satisfied", async () => {
    renderGate(fixture({ authenticated: true, role: "admin" }));
    expect(await screen.findByText("console-ready")).toBeInTheDocument();
  });

  it("drops back to login on primer:session-expired", async () => {
    let current = fixture({ authenticated: true, role: "admin" });
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/auth/status") return current;
      if (path === "/auth/sso/providers") return [];
      if (path === "/capabilities")
        return {
          version: "test",
          extras: {},
          speech: { stt_configured: false, tts_configured: false },
        };
      throw new Error(`unexpected apiGet ${path}`);
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <AuthGate>
          <p>console-ready</p>
        </AuthGate>
      </QueryClientProvider>,
    );
    await screen.findByText("console-ready");

    // The session ends: the gate's next read answers unauthenticated.
    current = fixture({ authenticated: false });
    window.dispatchEvent(new CustomEvent("primer:session-expired"));

    expect(
      await screen.findByRole("heading", { name: "Sign in" }),
    ).toBeInTheDocument();
    expect(useToastStore.getState().toasts.map((t) => t.message)).toContain(
      "Your session has ended. Sign in again.",
    );
  });
});
