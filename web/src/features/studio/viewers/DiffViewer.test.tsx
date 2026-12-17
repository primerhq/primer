import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { DiffViewer } from "./DiffViewer";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

const PATCH = [
  "@@ -1,3 +1,4 @@",
  " line one",
  "-removed line",
  "+added line",
  "+second added",
  " line three",
].join("\n");

function renderViewer() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/studio/w/ws-1/diff/abc1234567890"]}>
        <DiffViewer wid="ws-1" sha="abc1234567890" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/workspaces/ws-1/log")) {
      return {
        commits: [
          { sha: "abc1234567890", subject: "Turn 3", committed_at: null },
          { sha: "def5678901234", subject: "Turn 2", committed_at: null },
        ],
      };
    }
    if (path.startsWith("/workspaces/ws-1/commit/")) {
      return {
        sha: "abc1234567890",
        subject: "Turn 3",
        body: null,
        parent: "def5678901234",
        files: [
          {
            path: "sessions/sess-1/turn.log",
            status: "modified",
            patch: PATCH,
          },
        ],
      };
    }
    return {};
  });
});

describe("DiffViewer", () => {
  it("renders the commit header and the changed file", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("diff-viewer")).toBeInTheDocument(),
    );
    expect(screen.getByText("abc1234567890")).toBeInTheDocument();
    // The subject renders in the header (the history list repeats it in a
    // span, so scope to the header's paragraph).
    expect(screen.getByText("Turn 3", { selector: "p" })).toBeInTheDocument();
    expect(screen.getByTestId("diff-file")).toBeInTheDocument();
    expect(screen.getByText("sessions/sess-1/turn.log")).toBeInTheDocument();
  });

  it("renders + / - / @@ diff lines with their classes", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("diff-viewer")).toBeInTheDocument(),
    );
    const file = screen.getByTestId("diff-file");
    expect(file.textContent).toContain("added line");
    expect(file.textContent).toContain("removed line");
    expect(file.textContent).toContain("@@ -1,3 +1,4 @@");
    // The added line rides bg-success-dim, the removed line bg-danger-dim,
    // the hunk header the muted info tint.
    const addRow = Array.from(file.querySelectorAll("div")).find((el) =>
      el.className.includes("bg-success-dim"),
    );
    expect(addRow).toBeDefined();
    const delRow = Array.from(file.querySelectorAll("div")).find((el) =>
      el.className.includes("bg-danger-dim"),
    );
    expect(delRow).toBeDefined();
    const hunkRow = Array.from(file.querySelectorAll("div")).find((el) =>
      el.className.includes("text-info"),
    );
    expect(hunkRow).toBeDefined();
  });

  it("summarizes the file pill with +N / -N counts", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("diff-viewer")).toBeInTheDocument(),
    );
    const file = screen.getByTestId("diff-file");
    expect(file.textContent).toContain("+2");
    expect(file.textContent).toContain("-1");
  });

  it("lists the workspace history", async () => {
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("diff-history")).toBeInTheDocument(),
    );
    expect(screen.getByText("Turn 2")).toBeInTheDocument();
  });

  it("shows an error banner with Retry when the commit read fails", async () => {
    mockedGet.mockImplementation(async (path: string) => {
      if (path.startsWith("/workspaces/ws-1/commit/")) {
        throw Object.assign(new Error("boom"), { status: 500 });
      }
      return { commits: [] };
    });
    renderViewer();
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
    expect(screen.getByText("Could not read the commit")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});
