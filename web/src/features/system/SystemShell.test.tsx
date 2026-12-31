import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { SystemShell } from "./SystemShell";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

function renderAt(path: string, isAdmin: boolean) {
  isAdminRole = isAdmin;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/system/*" element={<SystemShell />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/auth/status")) {
      return {
        has_user: true,
        authenticated: true,
        role: isAdminRole ? "admin" : "user",
        username: "someone",
        sign_in_method: "session",
      };
    }
    if (
      path.startsWith("/auth/sso/identities") ||
      path.startsWith("/artifact_permissions")
    ) {
      return [];
    }
    return { items: [], total: 0 };
  });
});

// Set per-test via this flag read inside the mock above.
let isAdminRole = true;

describe("SystemShell", () => {
  it("shows all 10 sections across 3 clusters for an admin", async () => {
    isAdminRole = true;
    renderAt("/system/dashboard", true);
    // Wait for the admin nav to appear (auth resolves async).
    await screen.findByText("Operations");
    expect(screen.getByText("Access")).toBeInTheDocument();
    expect(screen.getByText("Services")).toBeInTheDocument();

    const nav = screen.getByRole("navigation", { name: "System" });
    const links = within(nav).getAllByRole("link");
    expect(links).toHaveLength(10);
    const labels = links.map((l) => l.textContent);
    expect(labels).toContain("Dashboard");
    expect(labels).toContain("Activity");
    expect(labels).toContain("Self-repair");
    expect(labels).toContain("Users");
    expect(labels).toContain("API keys");
    expect(labels).toContain("SSO");
    expect(labels).toContain("Trusted sites");
    expect(labels).toContain("MCP server");
    expect(labels).toContain("Internal collections");
    expect(labels).toContain("Profile");
  });

  it("shows only Profile for a non-admin", async () => {
    isAdminRole = false;
    renderAt("/system/profile", false);
    await screen.findByRole("link", { name: "Profile" });
    const nav = screen.getByRole("navigation", { name: "System" });
    const links = within(nav).getAllByRole("link");
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveTextContent("Profile");
    // Admin sections are absent.
    expect(screen.queryByText("Operations")).toBeNull();
    expect(screen.queryByRole("link", { name: "Users" })).toBeNull();
  });

  it("redirects a non-admin away from an admin-only route to Profile", async () => {
    isAdminRole = false;
    renderAt("/system/users", false);
    // The admin-only Users surface is not rendered; the profile lands instead.
    expect(await screen.findByText("Linked accounts")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /new user/i })).toBeNull();
    await waitFor(() => {
      const nav = screen.getByRole("navigation", { name: "System" });
      expect(within(nav).getAllByRole("link")).toHaveLength(1);
    });
  });
});
