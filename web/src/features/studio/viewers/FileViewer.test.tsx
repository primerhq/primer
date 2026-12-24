import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EditorView } from "@codemirror/view";
import { apiGet, apiPut } from "@/api/client";
import { isUnsaved, useDrafts } from "../drafts";
import { FileViewer } from "./FileViewer";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPut: vi.fn() };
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
  mockedGet.mockImplementation(async () => ({
    path: "a.txt",
    encoding: "text",
    content: disk,
    size_bytes: disk.length,
    etag: disk,
  }));
});

function renderViewers(client: QueryClient, panes = 1) {
  return render(
    <QueryClientProvider client={client}>
      {Array.from({ length: panes }, (_, i) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: the panes are fixed
        <FileViewer key={i} wid="ws-1" path="a.txt" />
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
    renderViewers(client);
    const view = await editor();
    disk = "changed elsewhere";
    await act(() => client.invalidateQueries({ queryKey: ["file-content"] }));

    await waitFor(() => expect(doc(view)).toBe("changed elsewhere"));
    expect(isUnsaved(held())).toBe(false);
    expect(screen.getByTestId("file-revert")).toBeDisabled();
  });
});
