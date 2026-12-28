import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
} from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { ApiError, apiDelete, apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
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

// `c` is kept: a test may change what is below between two reads.
function renderDialog(c: Case) {
  const { parent, status = "waiting" } = c;
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path.endsWith("/descendants")) {
      const items = c.items ?? [];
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
  render(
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
  return client;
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

it("drops what was cached for the deleted ones without reading them again", async () => {
  const client = renderDialog({ items: TWO });
  // A view of one of them that is still mounted when the delete returns.
  const read = vi.fn().mockResolvedValue({ id: "reader" });
  const unsubscribe = new QueryObserver(client, {
    queryKey: queryKeys.session("reader"),
    queryFn: read,
  }).subscribe(() => undefined);
  const parents = queryKeys.sessionDescendants("plan");
  client.setQueryData(parents, { total: 1 });
  await waitFor(() =>
    expect(client.getQueryData(queryKeys.session("reader"))).toBeDefined(),
  );
  await confirm("Delete 3 sessions");
  await waitFor(() =>
    expect(client.getQueryState(parents)?.isInvalidated).toBe(true),
  );
  expect(client.getQueryData(queryKeys.session("reader"))).toBeUndefined();
  expect(read).toHaveBeenCalledTimes(1);
  unsubscribe();
});

it("offers the choice when a child started before the delete", async () => {
  const tree: Case = {};
  renderDialog(tree);
  vi.mocked(apiDelete).mockImplementationOnce(() => {
    tree.items = [READER];
    return Promise.reject(new ApiError({ status: 409, title: "Conflict" }));
  });
  await confirm("Delete session");
  expect(
    await screen.findByRole("radio", { name: /Delete them too/ }),
  ).toBeChecked();
  await confirm("Delete 2 sessions");
  expect(apiDelete).toHaveBeenLastCalledWith(`${BASE}?children=cascade`);
});
