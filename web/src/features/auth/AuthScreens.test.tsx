import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { usePreferences } from "@/stores/preferences";
import { LoginScreen } from "./AuthScreens";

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

function renderLogin() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <LoginScreen onDone={vi.fn()} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedGet.mockImplementation(async () => []);
  mockedPost.mockReset();
  usePreferences.setState({ themeChoice: "dark" });
  document.documentElement.dataset.theme = "dark";
});

afterEach(() => {
  window.history.replaceState(null, "", "/console/");
  vi.unstubAllGlobals();
});

describe("auth screens", () => {
  it("renders the patterned backdrop and sign-in heading", () => {
    renderLogin();
    expect(screen.getByTestId("auth-backdrop")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    expect(
      screen.getByRole("heading", { name: "Sign in" }),
    ).toBeInTheDocument();
  });

  it("toggles password visibility without losing its label", async () => {
    const user = userEvent.setup();
    renderLogin();
    const password = screen.getByLabelText(/^password/i);
    expect(password).toHaveAttribute("type", "password");

    const show = screen.getByRole("button", { name: "Show password" });
    expect(show).toHaveAttribute("aria-pressed", "false");
    await user.click(show);
    expect(password).toHaveAttribute("type", "text");
    expect(screen.getByLabelText(/^password/i)).toBe(password);
    expect(
      screen.getByRole("button", { name: "Hide password" }),
    ).toHaveAttribute("aria-pressed", "true");

    await user.click(screen.getByRole("button", { name: "Hide password" }));
    expect(password).toHaveAttribute("type", "password");
  });

  it("toggles the document theme from the auth stage", async () => {
    const user = userEvent.setup();
    renderLogin();
    const toggle = screen.getByTestId("auth-theme-toggle");
    expect(document.documentElement.dataset.theme).toBe("dark");

    await user.click(toggle);
    expect(document.documentElement.dataset.theme).toBe("light");
    await user.click(toggle);
    expect(document.documentElement.dataset.theme).toBe("dark");
  });

  it("shows a tactile alert when login is refused", async () => {
    const user = userEvent.setup();
    mockedPost.mockRejectedValue(
      new ApiError({
        status: 401,
        title: "Unauthorized",
        detail: "Invalid operator credentials",
      }),
    );
    renderLogin();
    await user.type(screen.getByLabelText(/^username/i), "operator");
    await user.type(screen.getByLabelText(/^password/i), "secret");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Invalid operator credentials");
    expect(alert).toHaveClass("primer-auth-shake");
  });

  it("carries return_to into the single sign-on hand-off", async () => {
    const user = userEvent.setup();
    window.history.replaceState(
      null,
      "",
      "/console/?return_to=%2Ffiles%2Fws-1%2Fa.txt",
    );
    // The test environment does not let location.assign be spied on
    // directly, so the global location is stubbed whole and the click is
    // watched on the stub's own assign.
    const assign = vi.fn();
    vi.stubGlobal("location", {
      ...window.location,
      search: window.location.search,
      origin: window.location.origin,
      href: window.location.href,
      assign,
    });
    mockedGet.mockImplementation(async (path: string) => {
      if (path === "/auth/sso/providers")
        return [{ id: "okta 1", name: "Okta" }];
      return [];
    });
    renderLogin();

    await user.click(await screen.findByRole("button", { name: "Okta" }));
    expect(assign).toHaveBeenCalledWith(
      "/v1/auth/sso/okta%201/login?return_to=%2Ffiles%2Fws-1%2Fa.txt",
    );
  });
});
