import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { undo } from "@codemirror/commands";
import { EditorView } from "@codemirror/view";
import { ApiError, apiGet, apiPost, apiPut } from "@/api/client";
import { CONNECT } from "@/live/protocol";
import { FakeEventSource } from "@/test/stream";
import { isUnsaved, useDrafts } from "../drafts";
import { FileViewer } from "./FileViewer";
import { MdxPreview } from "./MdxPreview";
import { read } from "./mdx";

// The sealed frame is the test: the port the console hands over lands here.
const handed: { data: unknown; port: MessagePort }[] = [];
const real = Object.getOwnPropertyDescriptor(
  HTMLIFrameElement.prototype,
  "contentWindow",
);

beforeAll(() => {
  const happy = window as unknown as {
    happyDOM?: { settings: { disableIframePageLoading: boolean } };
  };
  if (happy.happyDOM) happy.happyDOM.settings.disableIframePageLoading = true;
  Object.defineProperty(HTMLIFrameElement.prototype, "contentWindow", {
    configurable: true,
    get: () => ({
      postMessage: (data: unknown, _: string, ports: MessagePort[]) => {
        handed.push({ data, port: ports[0] as MessagePort });
      },
    }),
  });
});

afterAll(() => {
  if (real) {
    Object.defineProperty(HTMLIFrameElement.prototype, "contentWindow", real);
  }
});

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

// happy-dom has no workers: this one does what mdx.worker.ts does.
class FakeWorker {
  onmessage: ((event: { data: unknown }) => void) | null = null;
  terminate(): void {}
  postMessage(source: string): void {
    queueMicrotask(() => this.onmessage?.({ data: read(source) }));
  }
}

// What the file holds on the server; its etag is its content.
let disk = "disk";

beforeEach(() => {
  useDrafts.setState({ owner: null, files: {}, messages: {} });
  localStorage.clear();
  sessionStorage.clear();
  disk = "disk";
  mockedPut.mockReset();
  vi.mocked(apiPost).mockResolvedValue({
    items: [{ id: "sess-1", name: "Invoices" }],
  });
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("Worker", FakeWorker);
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
  for (const { port } of handed.splice(0)) port.close();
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

// A client with the console config seeded, so the frame's address is there at
// the first render, as LiveBlock.test.tsx does.
function framedClient(): QueryClient {
  const client = new QueryClient();
  client.setQueryData(["console-config"], {
    docs_url: "",
    version: "",
    live_frame: "/live-answer/frame?v=1",
  });
  return client;
}

// The frame, loaded, and what the console has said to it.
async function loadedFrame() {
  const frame = await screen.findByTitle("Preview");
  fireEvent.load(frame);
  await waitFor(() => expect(handed).not.toHaveLength(0));
  const { data, port } = handed.at(-1) as (typeof handed)[number];
  expect(data).toBe(CONNECT);
  const said: unknown[] = [];
  port.onmessage = (event) => said.push(event.data);
  return { frame, port, said };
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

describe("FileViewer on a preview file", () => {
  it("opens an .mdx file on the preview, and Code shows the editor", async () => {
    disk = "# Title\n";
    renderViewers(framedClient(), 1, "report.mdx");
    const { frame, said } = await loadedFrame();
    expect(frame).toHaveAttribute("sandbox", "allow-scripts allow-forms");
    expect(frame).toHaveAttribute("src", "/live-answer/frame?v=1");
    await waitFor(() =>
      expect(said).toContainEqual(expect.objectContaining({ type: "source" })),
    );
    expect(screen.getByTestId("cm-host")).not.toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Code" }));
    expect(screen.getByTestId("cm-host")).toBeVisible();
    expect(screen.queryByTitle("Preview")).toBeNull();
  });

  it("says the line of a broken .mdx file and has no frame", async () => {
    disk = "{1 +}\n";
    renderViewers(framedClient(), 1, "broken.mdx");
    expect(await screen.findByRole("alert")).toHaveTextContent("Line 1");
    expect(screen.queryByTitle("Preview")).toBeNull();
  });

  // A worker that never answers, and how often one was ended.
  function silentWorker() {
    const ended = vi.fn();
    vi.stubGlobal(
      "Worker",
      class extends FakeWorker {
        override postMessage(): void {}
        override terminate = ended;
      },
    );
    return ended;
  }

  it("ends a translation that takes too long, and says so", () => {
    vi.useFakeTimers();
    const ended = silentWorker();
    render(<MdxPreview source="# Title" />);
    act(() => void vi.advanceTimersByTime(15_000));
    expect(screen.getByRole("alert")).toHaveTextContent("takes too long");
    expect(ended).toHaveBeenCalled();
  });

  it("ends a translation whose text changed, or whose preview closed", () => {
    const ended = silentWorker();
    const { rerender, unmount } = render(<MdxPreview source="# Old" />);
    rerender(<MdxPreview source="# New" />);
    expect(ended).toHaveBeenCalledTimes(1);
    unmount();
    expect(ended).toHaveBeenCalledTimes(2);
  });

  it("opens an .html file on the editor, and Preview shows the frame", async () => {
    disk = "<p>hi</p>\n";
    renderViewers(framedClient(), 1, "page.html");
    await editor();
    expect(screen.getByTestId("cm-host")).toBeVisible();
    expect(screen.queryByTitle("Preview")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Preview" }));
    const { frame } = await loadedFrame();
    expect(frame).toHaveAttribute("sandbox", "allow-scripts allow-forms");
  });
});
