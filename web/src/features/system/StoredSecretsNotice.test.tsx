import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StoredSecretsNotice } from "./StoredSecretsNotice";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);
const KEY_PATH = "/data/encryption.key";

let role: "admin" | "user" = "admin";
let protection: () => unknown = () => ({});

function stored(
  encrypted: boolean,
  source: string | null,
  path: string | null = null,
) {
  return { stored_secrets: { encrypted, source, path, old_key_can_go: false } };
}

function renderNotice() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <StoredSecretsNotice />
    </QueryClientProvider>,
  );
}

function asked(path: string) {
  return mockedGet.mock.calls.some(([called]) => called.startsWith(path));
}

// Its answer has been read and drawn: an absence checked before that proves nothing.
async function answered(path: string) {
  await waitFor(() => expect(asked(path)).toBe(true));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  role = "admin";
  protection = () => ({});
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/auth/status")) {
      return {
        has_user: true,
        authenticated: true,
        role,
        username: "ann",
        sign_in_method: "session",
      };
    }
    return path.startsWith("/setup/protection") ? protection() : {};
  });
});

describe("StoredSecretsNotice", () => {
  it("warns while the secrets are not encrypted, and cannot be closed", async () => {
    protection = () => stored(false, null);
    renderNotice();
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Stored secrets are not encrypted. Run primer encryption on on the server, then restart primer.",
    );
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("names a key primer made until somebody says they have a copy", async () => {
    protection = () => stored(true, "made", KEY_PATH);
    const first = renderNotice();
    expect(await screen.findByRole("status")).toHaveTextContent(
      `Primer made an encryption key at ${KEY_PATH}.`,
    );
    await userEvent.click(
      screen.getByRole("button", { name: "I have a copy" }),
    );
    expect(screen.queryByRole("status")).toBeNull();

    first.unmount();
    mockedGet.mockClear();
    renderNotice();
    await answered("/setup/protection");
    expect(screen.queryByRole("status")).toBeNull();
  });

  it.each([
    ["a key from the variable", () => stored(true, "variable")],
    ["a key file somebody named", () => stored(true, "file", KEY_PATH)],
    ["an answer without the part", () => ({})],
    [
      "a failed request",
      () => {
        throw new Error("no answer");
      },
    ],
  ])("draws nothing for %s", async (_name, answer) => {
    protection = answer;
    renderNotice();
    await answered("/setup/protection");
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("asks nothing for a person who is no admin", async () => {
    role = "user";
    renderNotice();
    await answered("/auth/status");
    expect(asked("/setup/protection")).toBe(false);
    expect(screen.queryByRole("status")).toBeNull();
  });
});
