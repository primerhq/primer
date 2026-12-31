import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { usePreferences } from "@/stores/preferences";
import { treeRow } from "@/test/session-tree";
import { ChildSessionsPanel } from "./ChildSessionsPanel";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

// What the panel is routed to, so a test can read where a click went.
function CurrentPath() {
  const { pathname } = useLocation();
  return <p data-testid="path">{pathname}</p>;
}

function renderPanel(canWrite = true) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ChildSessionsPanel wid="ws-alpha" sid="root" canWrite={canWrite} />
        <CurrentPath />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

const BELOW = {
  total: 3,
  running: 1,
  needs_person: 0,
  hidden: 1,
  items: [
    treeRow("Import", { parent_session_id: "root" }),
    treeRow("Reader", { parent_session_id: "Import" }),
  ],
};

beforeEach(() => {
  vi.mocked(apiGet).mockReset();
  vi.mocked(apiPost).mockReset();
  usePreferences.setState({ openedSessionIds: {} });
});

it("draws nothing for a session with nothing below", async () => {
  vi.mocked(apiGet).mockResolvedValue({ total: 0, items: [] });
  const { client } = renderPanel();
  await waitFor(() =>
    expect(
      client.getQueryState(queryKeys.sessionDescendants("root"))?.status,
    ).toBe("success"),
  );
  expect(screen.queryByRole("button")).toBeNull();
});

it("shows the counts, the tree, and stops the whole group", async () => {
  vi.mocked(apiGet).mockResolvedValue(BELOW);
  vi.mocked(apiPost).mockResolvedValue({});
  renderPanel();
  await userEvent.click(
    await screen.findByRole("button", { name: "3 sessions below, 1 working" }),
  );
  expect(screen.getByRole("treeitem", { name: /Reader/ })).toBeInTheDocument();
  expect(
    screen.getByText("1 more is in a workspace you cannot open."),
  ).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Stop all" }));
  expect(apiPost).toHaveBeenCalledWith(
    "/workspaces/ws-alpha/sessions/root/interrupt?with_children=true",
    {},
  );
});

it("opens a multiplexed chat of this session", async () => {
  vi.mocked(apiGet).mockResolvedValue(BELOW);
  renderPanel();
  await userEvent.click(
    await screen.findByRole("button", { name: "Multiplexed Chat" }),
  );
  expect(await screen.findByTestId("path")).toHaveTextContent(
    "/studio/w/ws-alpha/m/root",
  );
});

it("keeps the group controls from someone who may only read", async () => {
  vi.mocked(apiGet).mockResolvedValue(BELOW);
  renderPanel(false);
  await userEvent.click(
    await screen.findByRole("button", { name: /sessions below/ }),
  );
  for (const name of ["Stop all", "Pause all", "Resume all"]) {
    expect(screen.getByRole("button", { name })).toBeDisabled();
  }
});

it("heads each workspace the family runs in, this one first", async () => {
  const elsewhere = {
    workspace_id: "ws-beta",
    workspace_name: "Reading room",
  };
  vi.mocked(apiGet).mockResolvedValue({
    ...BELOW,
    items: [
      treeRow("Reader", { parent_session_id: "root", ...elsewhere }),
      treeRow("Import", { parent_session_id: "root" }),
    ],
  });
  renderPanel();
  await userEvent.click(
    await screen.findByRole("button", { name: /sessions below/ }),
  );
  const headings = screen.getAllByRole("heading", { level: 3 });
  expect(headings).toHaveLength(2);
  expect(headings[1]).toHaveTextContent("Reading room");
  const other = screen.getByRole("region", { name: "Reading room" });
  expect(
    within(other).getByRole("treeitem", { name: /Reader/ }),
  ).toBeInTheDocument();
  expect(within(other).queryByRole("treeitem", { name: /Import/ })).toBeNull();
});
