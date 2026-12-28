import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { apiDelete, apiGet } from "@/api/client";
import type { SessionTreeRow } from "@/api/types";
import { treeRow } from "@/test/session-tree";
import { DeleteSessionDialog } from "./DeleteSessionDialog";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiDelete: vi.fn() };
});

interface Case {
  parent?: boolean;
  status?: string;
  items?: SessionTreeRow[];
}

function renderDialog({ parent, status = "waiting", items = [] }: Case) {
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path.endsWith("/descendants")) {
      return {
        total: items.length,
        running: items.filter((r) => r.session_state === "running").length,
        needs_person: 0,
        hidden: 0,
        items,
      };
    }
    if (path === "/sessions/plan") return { id: "plan", name: "Plan" };
    return { id: "import", status, parent_session_id: parent ? "plan" : null };
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <DeleteSessionDialog
          wid="ws-alpha"
          sid="import"
          name="Import the data"
          onClose={() => undefined}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const READER = treeRow("reader", { parent_session_id: "import" });
const TWO = [
  READER,
  treeRow("writer", {
    parent_session_id: "import",
    session_state: "running",
    status: "running",
  }),
];
const BASE = "/workspaces/ws-alpha/sessions/import";

async function confirm(name: string) {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
  await userEvent.click(button);
}

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiDelete).mockReset();
  vi.mocked(apiDelete).mockResolvedValue(undefined);
});

it("asks nothing about children when there are none", async () => {
  renderDialog({});
  await confirm("Delete session");
  expect(screen.queryByRole("radio")).toBeNull();
  expect(apiDelete).toHaveBeenCalledWith(BASE);
});

it("deletes them too unless told otherwise", async () => {
  renderDialog({ items: TWO });
  expect(
    await screen.findByText("There are 2 sessions below it. 1 is working now."),
  ).toBeInTheDocument();
  expect(screen.getByRole("radio", { name: /Delete them too/ })).toBeChecked();
  await confirm("Delete 3 sessions");
  expect(apiDelete).toHaveBeenCalledWith(`${BASE}?children=cascade&force=true`);
});

it.each<[string, boolean, string]>([
  ["moves them up to the parent", true, 'They move up to "Plan".'],
  [
    "leaves a root's children on their own",
    false,
    "They become sessions of their own.",
  ],
])("keeping %s", async (_, parent, words) => {
  renderDialog({ parent, items: [READER] });
  await userEvent.click(
    await screen.findByRole("radio", { name: new RegExp(words) }),
  );
  await confirm("Delete session");
  expect(apiDelete).toHaveBeenCalledWith(`${BASE}?children=keep`);
});

it("keeps them when one of them may not be deleted", async () => {
  renderDialog({ items: [treeRow("other", { deletable: false })] });
  const too = await screen.findByRole("radio", {
    name: /Not possible: 1 of them is in a workspace you cannot change/,
  });
  expect(too).toBeDisabled();
  expect(screen.getByRole("radio", { name: /Keep them/ })).toBeChecked();
  await confirm("Delete session");
  expect(apiDelete).toHaveBeenCalledWith(`${BASE}?children=keep`);
});

it("forces the delete of a tree that waits for an answer", async () => {
  // Parked on a person, the server still calls it running.
  renderDialog({
    items: [
      treeRow("asks", {
        status: "running",
        session_state: "parked",
        needs_person: true,
      }),
    ],
  });
  await screen.findByText("There is 1 session below it.");
  await confirm("Delete 2 sessions");
  expect(apiDelete).toHaveBeenCalledWith(`${BASE}?children=cascade&force=true`);
});
