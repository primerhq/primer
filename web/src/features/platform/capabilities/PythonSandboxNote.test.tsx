import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { PythonSandboxNote } from "./PythonSandboxNote";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);

function renderNote() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <PythonSandboxNote toolsetId="py-tools" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("PythonSandboxNote", () => {
  it("says the code runs in a sandbox when confines_code is true", async () => {
    mockedGet.mockResolvedValue({ confines_code: true });
    renderNote();
    expect(
      await screen.findByText(/This server runs the code in a sandbox\./),
    ).toBeInTheDocument();
  });

  it("says only an admin may write when confines_code is false", async () => {
    mockedGet.mockResolvedValue({ confines_code: false });
    renderNote();
    expect(
      await screen.findByText(/Only an admin may write it here\./),
    ).toBeInTheDocument();
  });

  it("draws nothing when the read fails", async () => {
    mockedGet.mockRejectedValue(new Error("boom"));
    renderNote();
    await waitFor(() => expect(mockedGet).toHaveBeenCalled());
    expect(
      screen.queryByText(/This server runs the code in a sandbox\./),
    ).toBeNull();
    expect(screen.queryByText(/Only an admin may write it here\./)).toBeNull();
  });
});
