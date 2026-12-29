import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGate } from "./AuthGate";
import { useAuth } from "./useAuth";
import { useToastStore } from "@/components/ui";
import type { AuthStatus } from "@/api/types";

// The sign-in round trip leaves through location.replace; the tests only
// watch the hand-off, so the navigation itself is replaced by a spy.
vi.mock("./return-to", async (importOriginal) => ({
  ...(await importOriginal()),
  leaveFor: vi.fn(),
}));

import { leaveFor } from "./return-to";

const mockedLeaveFor = vi.mocked(leaveFor);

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
    // The setup wizard's resume reads: an empty install answers with
    // empty pages, which keeps the wizard on its first step.
    if (path.startsWith("/llm_providers")) return { items: [] };
    if (path.startsWith("/model_profiles")) return { items: [] };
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

function LogOut({ first }: { first: () => void }) {
  const { logout } = useAuth();
  return (
    <button
      type="button"
      onClick={() => {
        first();
        void logout();
      }}
    >
      Log out
    </button>
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedLeaveFor.mockClear();
  useToastStore.setState({ toasts: [] });
});

afterEach(() => {
  window.history.replaceState(null, "", "/console/");
});

describe("the return_to hand-off", () => {
  it("leaves for the stored path once the gate is satisfied", async () => {
    window.history.replaceState(
      null,
      "",
      "/console/?return_to=%2Ffiles%2Fws-1%2Fa.txt",
    );
    renderGate(fixture({ authenticated: true, role: "admin" }));
    await vi.waitFor(() =>
      expect(mockedLeaveFor).toHaveBeenCalledExactlyOnceWith(
        "/files/ws-1/a.txt",
      ),
    );
    expect(screen.queryByText("console-ready")).not.toBeInTheDocument();
  });

  it("opens the console when the path was a download and the page stayed", async () => {
    window.history.replaceState(
      null,
      "",
      "/console/?return_to=%2Ffiles%2Fws-1%2Fa.zip",
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderGate(fixture({ authenticated: true, role: "admin" }));
      await vi.waitFor(() =>
        expect(mockedLeaveFor).toHaveBeenCalledExactlyOnceWith(
          "/files/ws-1/a.zip",
        ),
      );
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(screen.getByText("console-ready")).toBeInTheDocument();
      expect(mockedLeaveFor).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it("stays on the sign-in screen while unauthenticated", async () => {
    window.history.replaceState(
      null,
      "",
      "/console/?return_to=%2Ffiles%2Fws-1%2Fa.txt",
    );
    renderGate(fixture({ authenticated: false }));
    expect(
      await screen.findByRole("heading", { name: "Sign in" }),
    ).toBeInTheDocument();
    expect(mockedLeaveFor).not.toHaveBeenCalled();
  });

  it("does not leave while a forced password change is pending", async () => {
    window.history.replaceState(
      null,
      "",
      "/console/?return_to=%2Ffiles%2Fws-1%2Fa.txt",
    );
    renderGate(
      fixture({
        authenticated: true,
        role: "admin",
        must_change_password: true,
      }),
    );
    expect(await screen.findByText("Change your password")).toBeInTheDocument();
    expect(mockedLeaveFor).not.toHaveBeenCalled();
  });

  it("opens the console unchanged when there is no return_to", async () => {
    renderGate(fixture({ authenticated: true, role: "admin" }));
    expect(await screen.findByText("console-ready")).toBeInTheDocument();
    expect(mockedLeaveFor).not.toHaveBeenCalled();
  });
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

  it("never shows the register screen to an authenticated install without an account", async () => {
    // The auth-disabled shape: authenticated with no account yet. The
    // register route refuses when auth is disabled, so the gate must not
    // dead-end the install on it (the legacy gate orders the same way).
    renderGate(
      fixture({
        has_user: false,
        authenticated: true,
        role: "admin",
      }),
    );
    expect(await screen.findByText("console-ready")).toBeInTheDocument();
    expect(
      screen.queryByText("Create your operator account"),
    ).not.toBeInTheDocument();
  });

  it("enters the console when the admin skips first-run setup", async () => {
    renderGate(
      fixture({ authenticated: true, role: "admin", setup_complete: false }),
    );
    // The wizard holds the gate until the operator skips it.
    const skip = await screen.findByRole("button", { name: "Skip to console" });
    expect(screen.queryByText("console-ready")).not.toBeInTheDocument();
    await userEvent.click(skip);
    expect(await screen.findByText("console-ready")).toBeInTheDocument();
  });

  it("shows the sign-in screen at once when somebody inside the console logs out", async () => {
    let current = fixture({ authenticated: true, role: "admin" });
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/auth/status") return current;
      if (path === "/auth/sso/providers") return [];
      return {};
    });
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <AuthGate>
          <LogOut
            first={() => {
              current = fixture({ authenticated: false });
            }}
          />
        </AuthGate>
      </QueryClientProvider>,
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Log out" }),
    );
    expect(
      await screen.findByRole("heading", { name: "Sign in" }),
    ).toBeInTheDocument();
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
