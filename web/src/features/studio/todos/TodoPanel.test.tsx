import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { apiGet, apiPost } from "@/api/client";
import { usePreferences } from "@/stores/preferences";
import { FakeEventSource } from "@/test/stream";
import { TodoPanel } from "./TodoPanel";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

const KEY = ["todos", "ws-1", "sess-1"];

const file = (path: string, content: string | null) => ({
  path,
  content,
  size_bytes: content?.length ?? 300_000,
  etag: "e1",
});

const SHARED = [
  "# Todos",
  "- [ ] T-1 Write the guide",
  "- [~] T-2 (sess-42 2026-12-23) Parse the invoices",
  "- [x] T-3 (2026-12-21, reports/feb.md) Total February",
  "- [-] T-4 (2026-12-21, closed) Order badges",
  "<!-- next id: T-5 -->",
].join("\n");

const shared = () => file("workspace.todo", SHARED);
const own = () => file("todos/sess-1.todo", "- [ ] T-1 Read the parser\n");

beforeEach(() => {
  vi.stubGlobal("EventSource", FakeEventSource);
  FakeEventSource.opened = [];
  usePreferences.setState({ todoFolded: { workspace: null, session: null } });
  mockedGet.mockReset();
  mockedGet.mockResolvedValue({ workspace: shared(), session: own() });
  mockedPost.mockReset();
  mockedPost.mockResolvedValue({
    items: [{ id: "sess-42", name: "Research" }],
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function renderPanel() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Routes>
          <Route path="/" element={<TodoPanel wid="ws-1" sid="sess-1" />} />
          <Route path="/studio/w/:wid/files/*" element={<p>the file tab</p>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { client, ...view };
}

const card = (kind: string) => within(screen.getByTestId(`todo-card:${kind}`));

describe("TodoPanel", () => {
  it.each([
    ["an answer without the fields", {}],
    ["no files", { workspace: null, session: null }],
    [
      "a list without items",
      { workspace: file("workspace.todo", "# Todos\n"), session: null },
    ],
  ])("draws nothing for %s", async (_name, answer) => {
    mockedGet.mockResolvedValue(answer);
    const { client } = renderPanel();
    await waitFor(() =>
      expect(client.getQueryState(KEY)?.status).toBe("success"),
    );
    expect(screen.queryByTestId("todo-panel")).toBeNull();
  });

  it("draws a card per list, with the finished items behind a button", async () => {
    renderPanel();
    await screen.findByTestId("todo-panel");
    expect(mockedGet.mock.calls[0]?.[0]).toBe(
      "/workspaces/ws-1/todos?session_id=sess-1",
    );
    // Dropped counts as finished.
    expect(card("workspace").getByText("2 of 4 done")).toBeInTheDocument();
    expect(card("session").getByText("0 of 1 done")).toBeInTheDocument();
    expect(card("workspace").getAllByTestId("todo-row")).toHaveLength(2);
    expect(
      await card("workspace").findByText("Research 2026-12-23"),
    ).toBeInTheDocument();
    // Not the green of a finished item.
    expect(
      card("workspace").getByText("In progress").parentElement,
    ).toHaveClass("text-info");
    await userEvent.click(card("workspace").getByTestId("todo-finished"));
    expect(card("workspace").getAllByTestId("todo-row")).toHaveLength(4);
  });

  it("draws the session's list alone, and opens its file by the title", async () => {
    mockedGet.mockResolvedValue({ workspace: null, session: own() });
    renderPanel();
    await screen.findByTestId("todo-panel");
    expect(screen.queryByTestId("todo-card:workspace")).toBeNull();
    await userEvent.click(
      screen.getByRole("button", {
        name: "This session: open todos/sess-1.todo",
      }),
    );
    expect(screen.getByText("the file tab")).toBeInTheDocument();
  });

  it("marks a line out of format and a date that is past", async () => {
    mockedGet.mockResolvedValue({
      workspace: file(
        "workspace.todo",
        "- [ ] T-1 Old | due 2000-01-01\n- [ ] T-2 Later | due 2999-01-01\n- [?] T-3 Odd\n",
      ),
      session: null,
    });
    renderPanel();
    await screen.findByTestId("todo-panel");
    expect(screen.getByText("- [?] T-3 Odd")).toBeInTheDocument();
    expect(screen.getByText("not in the list format")).toBeInTheDocument();
    expect(screen.getByText("due 1 Jan 2000")).toHaveClass("text-danger");
    expect(screen.getByText("due 1 Jan 2999")).not.toHaveClass("text-danger");
  });

  it("counts and draws items with a label of their own or none", async () => {
    mockedGet.mockResolvedValue({
      workspace: null,
      session: file(
        "todos/sess-1.todo",
        "- [x] B2-1 Inspect\n- [x] T-1 Write\n- [ ] Send\n",
      ),
    });
    renderPanel();
    await screen.findByTestId("todo-panel");
    expect(card("session").getByText("2 of 3 done")).toBeInTheDocument();
    expect(card("session").getByText("Send")).toBeInTheDocument();
    await userEvent.click(card("session").getByTestId("todo-finished"));
    expect(card("session").getByText("B2-1")).toBeInTheDocument();
    expect(screen.queryByText("not in the list format")).toBeNull();
  });

  it("says when a list is too large to show", async () => {
    mockedGet.mockResolvedValue({
      workspace: file("workspace.todo", null),
      session: null,
    });
    renderPanel();
    await screen.findByTestId("todo-panel");
    expect(screen.getByText("Too large to show here.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open the file" })).toBeVisible();
  });

  it("keeps a fold", async () => {
    const first = renderPanel();
    await screen.findByTestId("todo-panel");
    const fold = () =>
      card("workspace").getByRole("button", { name: "Workspace list" });
    expect(fold()).toHaveAttribute("aria-expanded", "true");
    await userEvent.click(fold());
    expect(card("workspace").queryAllByTestId("todo-row")).toHaveLength(0);
    expect(usePreferences.getState().todoFolded.workspace).toBe(true);

    first.unmount();
    renderPanel();
    await screen.findByTestId("todo-panel");
    expect(fold()).toHaveAttribute("aria-expanded", "false");
  });

  it("starts folded when it is narrow", async () => {
    const width = vi
      .spyOn(HTMLElement.prototype, "clientWidth", "get")
      .mockReturnValue(400);
    renderPanel();
    await screen.findByTestId("todo-panel");
    expect(screen.queryAllByTestId("todo-row")).toHaveLength(0);
    width.mockRestore();
  });

  it("reads once for many tool results, and not for other frames", async () => {
    renderPanel();
    await screen.findByTestId("todo-panel");
    const reads = mockedGet.mock.calls.length;
    vi.useFakeTimers();
    const tap = FakeEventSource.opened[0];
    let seq = 0;
    const frame = (cls: string) => {
      seq += 1;
      tap?.onmessage?.({
        data: JSON.stringify({ class: cls, session_id: "sess-9", seq }),
      } as MessageEvent);
    };
    const second = () => act(() => vi.advanceTimersByTimeAsync(1000));

    for (let i = 0; i < 10; i += 1) frame("tool_result");
    await second();
    expect(mockedGet.mock.calls.length).toBe(reads + 1);

    frame("assistant_token");
    await second();
    expect(mockedGet.mock.calls.length).toBe(reads + 1);
  });

  it("keeps the last list when a read fails", async () => {
    const { client } = renderPanel();
    await screen.findByTestId("todo-panel");
    mockedGet.mockRejectedValue(new Error("offline"));
    await act(() => client.invalidateQueries({ queryKey: KEY }));
    await waitFor(() =>
      expect(client.getQueryState(KEY)?.status).toBe("error"),
    );
    expect(card("session").getByText("Read the parser")).toBeInTheDocument();
  });
});
