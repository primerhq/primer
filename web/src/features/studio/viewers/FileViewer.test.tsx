import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { undo } from "@codemirror/commands";
import { EditorView } from "@codemirror/view";
import { ApiError, apiGet, apiPost, apiPut } from "@/api/client";
import { FakeEventSource } from "@/test/stream";
import { isUnsaved, useDrafts } from "../drafts";
import { FileViewer } from "./FileViewer";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn(), apiPut: vi.fn() };
});

// Write access from the first render: the editor is built once.
vi.mock("@/features/auth/useAuth", () => ({
  useAuth: () => ({ isAdmin: true, auth: null }),
}));

const mockedGet = vi.mocked(apiGet);
const mockedPut = vi.mocked(apiPut);

// What the file holds on the server; its etag is its content.
let disk = "disk";

beforeEach(() => {
  useDrafts.setState({ owner: null, files: {}, messages: {} });
  disk = "disk";
  mockedPut.mockReset();
  vi.mocked(apiPost).mockResolvedValue({
    items: [{ id: "sess-1", name: "Invoices" }],
  });
  vi.stubGlobal("EventSource", FakeEventSource);
  FakeEventSource.opened = [];
  mockedGet.mockImplementation(async () => ({
    path: "a.txt",
    encoding: "text",
    content: disk,
    size_bytes: disk.length,
    etag: disk,
  }));
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function renderViewers(client: QueryClient, panes = 1, path = "a.txt") {
  return render(
    <QueryClientProvider client={client}>
      {Array.from({ length: panes }, (_, i) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: the panes are fixed
        <FileViewer key={i} wid="ws-1" path={path} />
      ))}
    </QueryClientProvider>,
  );
}

async function editors(count = 1): Promise<EditorView[]> {
  return waitFor(() => {
    const views = screen
      .queryAllByTestId("cm-host")
      .map((host) => EditorView.findFromDOM(host))
      .filter((view): view is EditorView => view != null);
    expect(views).toHaveLength(count);
    return views;
  });
}

async function editor(): Promise<EditorView> {
  return (await editors())[0] as EditorView;
}

const type = (view: EditorView, insert: string) =>
  act(() => {
    view.dispatch({ changes: { from: view.state.doc.length, insert } });
  });

const undoIn = (view: EditorView) =>
  act(() => {
    undo(view);
  });

const doc = (view: EditorView) => view.state.doc.toString();
const held = () => useDrafts.getState().files["ws-1:a.txt"];

describe("FileViewer unsaved edits", () => {
  it("are still there when the editor is built again", async () => {
    const client = new QueryClient();
    const first = renderViewers(client);
    type(await editor(), " mine");
    first.unmount();

    renderViewers(client);
    expect(doc(await editor())).toBe("disk mine");
    expect(screen.getByTestId("file-revert")).toBeEnabled();
  });

  it("show in both panes of a split", async () => {
    renderViewers(new QueryClient(), 2);
    const [left, right] = (await editors(2)) as [EditorView, EditorView];
    type(left, " mine");
    expect(doc(right)).toBe("disk mine");
  });

  it("typed while a save is in flight stay unsaved, and can be saved", async () => {
    let finish = () => {};
    mockedPut.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = () => resolve(null);
        }),
    );
    renderViewers(new QueryClient());
    const view = await editor();
    type(view, " one");
    await userEvent.click(screen.getByTestId("file-save"));
    type(view, " two");
    disk = "disk one";
    await act(async () => finish());

    await waitFor(() => expect(held()?.etag).toBe("disk one"));
    expect(held()?.saved).toBe("disk one");
    expect(isUnsaved(held())).toBe(true);
    expect(doc(view)).toBe("disk one two");
  });

  it("are not claimed for a clean file that is read again", async () => {
    const client = new QueryClient();
    renderViewers(client, 2);
    const views = await editors(2);
    disk = "changed elsewhere";
    await act(() => client.invalidateQueries({ queryKey: ["file-content"] }));

    for (const view of views) {
      await waitFor(() => expect(doc(view)).toBe("changed elsewhere"));
      // What came from the disk is not an edit to undo.
      undoIn(view);
      expect(doc(view)).toBe("changed elsewhere");
    }
    expect(isUnsaved(held())).toBe(false);
    for (const revert of screen.getAllByTestId("file-revert")) {
      expect(revert).toBeDisabled();
    }
  });

  it("can still be undone after they were saved and read back", async () => {
    mockedPut.mockImplementationOnce(async () => {
      disk = "disk mine";
      return null;
    });
    renderViewers(new QueryClient());
    const view = await editor();
    type(view, " mine");
    await userEvent.click(screen.getByTestId("file-save"));
    await waitFor(() => expect(held()?.etag).toBe("disk mine"));

    undoIn(view);
    expect(doc(view)).toBe("disk");
  });

  const changedOnDisk = () =>
    new ApiError({ status: 412, title: "Precondition Failed" });

  it("are dropped by Reload for what the disk holds, also when already read", async () => {
    mockedPut.mockRejectedValueOnce(changedOnDisk());
    const client = new QueryClient();
    renderViewers(client, 2);
    const [left, right] = (await editors(2)) as [EditorView, EditorView];
    type(left, " mine");
    disk = "theirs";
    await userEvent.click(screen.getAllByTestId("file-save")[0] as HTMLElement);
    await screen.findByText("Changed on disk");
    // A window focus may have read the new content before the person asks.
    await act(() => client.invalidateQueries({ queryKey: ["file-content"] }));
    expect(doc(left)).toBe("disk mine");

    await userEvent.click(screen.getByRole("button", { name: "Reload" }));
    await waitFor(() => expect(doc(left)).toBe("theirs"));
    expect(doc(right)).toBe("theirs");
    expect(isUnsaved(held())).toBe(false);
    expect(screen.queryByText("Changed on disk")).toBeNull();
  });

  it("replace the version on disk when saved again after a refusal", async () => {
    mockedPut.mockRejectedValueOnce(changedOnDisk()).mockResolvedValue(null);
    renderViewers(new QueryClient());
    type(await editor(), " mine");
    await userEvent.click(screen.getByTestId("file-save"));
    await screen.findByText("Changed on disk");
    await userEvent.click(screen.getByTestId("file-save"));

    await waitFor(() => expect(mockedPut).toHaveBeenCalledTimes(2));
    const [first, second] = mockedPut.mock.calls.map((call) => call[0]);
    expect(first).toContain("&etag=disk");
    expect(second).not.toContain("etag=");
    await waitFor(() =>
      expect(screen.queryByText("Changed on disk")).toBeNull(),
    );
  });

  it("have the to-do lists read again when saved", async () => {
    mockedPut.mockResolvedValue(null);
    const client = new QueryClient();
    client.setQueryData(["todos", "ws-1", "sess-1"], {});
    renderViewers(client);
    type(await editor(), " mine");
    await userEvent.click(screen.getByTestId("file-save"));

    await waitFor(() =>
      expect(
        client.getQueryState(["todos", "ws-1", "sess-1"])?.isInvalidated,
      ).toBe(true),
    );
  });
});

describe("FileViewer on a .todo file", () => {
  const PATH = "todos/sess-1.todo";

  it("opens as a list with the unsaved text, and Code shows the editor", async () => {
    disk = "# Steps\n\n- [ ] T-1 Read the parser\n";
    renderViewers(new QueryClient(), 1, PATH);
    const view = await editor();
    expect(screen.getByTestId("todo-view")).toBeInTheDocument();
    expect(screen.getByTestId("cm-host")).not.toBeVisible();
    // A session's list is headed by the session's name.
    expect(
      await screen.findByRole("heading", { name: "Invoices" }),
    ).toBeInTheDocument();

    type(view, "- [ ] T-2 Write the test\n");
    expect(screen.getAllByTestId("todo-row")).toHaveLength(2);

    await userEvent.click(screen.getByRole("button", { name: "Code" }));
    expect(screen.getByTestId("cm-host")).toBeVisible();
    expect(screen.queryByTestId("todo-view")).toBeNull();
  });

  it("follows a tool result while nothing is unsaved", async () => {
    disk = "- [ ] T-1 Read the parser\n";
    renderViewers(new QueryClient(), 1, PATH);
    const view = await editor();
    vi.useFakeTimers();
    let seq = 0;
    const toolResult = async () => {
      seq += 1;
      FakeEventSource.opened[0]?.onmessage?.({
        data: JSON.stringify({ class: "tool_result", session_id: "s", seq }),
      } as MessageEvent);
      // A second for the read, and a little for the answer to be told.
      await act(() => vi.advanceTimersByTimeAsync(1100));
    };

    disk = "- [x] T-1 Read the parser\n";
    await toolResult();
    expect(doc(view)).toBe(disk);

    type(view, "- [ ] T-2 mine\n");
    const reads = mockedGet.mock.calls.length;
    await toolResult();
    expect(mockedGet.mock.calls.length).toBe(reads);
  });
});
