import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SecretRefInput } from "./SecretRefInput";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);

function renderInput(value: string, onChange = vi.fn()) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <SecretRefInput value={value} onChange={onChange} aria-label="API key" />
    </QueryClientProvider>,
  );
  return onChange;
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockResolvedValue({
    items: [{ name: "OPENAI_API_KEY" }, { name: "GEMINI_API_KEY" }],
    total: 2,
  });
});

describe("SecretRefInput", () => {
  it("masks a plain value by default and reveals it with the eye toggle", async () => {
    renderInput("sk-plain");
    const input = screen.getByLabelText("API key");
    expect(input).toHaveAttribute("type", "password");
    await userEvent.click(screen.getByRole("button", { name: "Show value" }));
    expect(input).toHaveAttribute("type", "text");
  });

  it(`shows a \${secret:NAME} reference in monospace with a Secret pill`, () => {
    renderInput(`\${secret:OPENAI_API_KEY}`);
    expect(screen.getByText("Secret")).toBeInTheDocument();
    // The reference stays visible (monospace), not masked.
    expect(screen.getByLabelText("API key")).toHaveValue(
      `\${secret:OPENAI_API_KEY}`,
    );
  });

  it("inserts a reference from the secret picker in one click", async () => {
    const onChange = renderInput("");
    await userEvent.click(
      screen.getByRole("button", { name: "Insert a secret reference" }),
    );
    await waitFor(() =>
      expect(mockedGet).toHaveBeenCalledWith(
        "/secrets?limit=200",
        expect.anything(),
      ),
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "GEMINI_API_KEY" }),
    );
    expect(onChange).toHaveBeenCalledWith(`\${secret:GEMINI_API_KEY}`);
  });
});
