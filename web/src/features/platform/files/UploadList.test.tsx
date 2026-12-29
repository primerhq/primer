import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { UploadButton } from "./UploadButton";
import { UploadList } from "./UploadList";
import { cancelUploads, sendAgain, useUploads } from "./uploads";
import type { Upload } from "./uploads";

vi.mock("./uploads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./uploads")>()),
  sendAgain: vi.fn(),
  cancelUploads: vi.fn(),
}));

let nextId = 100;

function makeUpload(workspaceId: string, patch: Partial<Upload> = {}): Upload {
  nextId += 1;
  return {
    id: nextId,
    workspaceId,
    path: `file-${nextId}.txt`,
    file: new File(["x"], `file-${nextId}.txt`),
    overwrite: false,
    status: "waiting",
    progress: 0,
    problem: null,
    ...patch,
  };
}

function setRows(...rows: Upload[]) {
  useUploads.setState({ uploads: rows });
}

afterEach(() => {
  vi.clearAllMocks();
  useUploads.setState({ uploads: [] });
});

describe("UploadList", () => {
  it("hides uploads of another workspace", () => {
    setRows(makeUpload("ws-other", { path: "elsewhere/x.pdf" }));
    render(<UploadList workspaceId="ws-1" />);
    expect(screen.queryByRole("region", { name: "Uploads" })).toBeNull();
  });

  it("tells a screen reader when something changes, from an element that is always there", () => {
    render(<UploadList workspaceId="ws-1" />);
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();
    act(() => setRows(makeUpload("ws-1", { status: "taken" })));
    expect(screen.getByRole("status")).toBe(status);
    expect(status).toHaveTextContent("1 upload needs you");
  });

  it("shows a sending row's percent", () => {
    const sending = makeUpload("ws-1", {
      status: "sending",
      progress: 0.42,
      path: "reports/may.pdf",
    });
    setRows(sending);
    render(<UploadList workspaceId="ws-1" />);
    expect(screen.getByRole("region", { name: "Uploads" })).toBeInTheDocument();
    expect(screen.getByText("42%")).toBeInTheDocument();
    expect(
      screen.getByLabelText("Upload of reports/may.pdf"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Cancel reports/may.pdf" }),
    ).toBeInTheDocument();
  });

  it("offers no Cancel once a file is all sent: the server is saving it", async () => {
    const saving = makeUpload("ws-1", {
      status: "sending",
      progress: 1,
      path: "reports/may.pdf",
    });
    const [one, two] = [makeUpload("ws-1"), makeUpload("ws-1")];
    setRows(saving, one, two);
    render(<UploadList workspaceId="ws-1" />);
    expect(screen.getByText("Saving")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Cancel reports/may.pdf" }),
    ).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Cancel all" }));
    expect(vi.mocked(cancelUploads)).toHaveBeenCalledWith([one.id, two.id]);
  });

  it("Replace on a taken row sends it again, replacing", async () => {
    const taken = makeUpload("ws-1", {
      status: "taken",
      problem: "There is a file with this name.",
      path: "reports/may.pdf",
    });
    setRows(taken);
    render(<UploadList workspaceId="ws-1" />);
    await userEvent.click(
      screen.getByRole("button", { name: "Replace reports/may.pdf" }),
    );
    expect(vi.mocked(sendAgain)).toHaveBeenCalledWith([taken.id], true);
  });

  it("Retry on a failed row sends it again", async () => {
    const failed = makeUpload("ws-1", {
      status: "failed",
      problem: "The machine is offline.",
      path: "reports/june.pdf",
    });
    setRows(failed);
    render(<UploadList workspaceId="ws-1" />);
    await userEvent.click(
      screen.getByRole("button", { name: "Retry reports/june.pdf" }),
    );
    expect(vi.mocked(sendAgain)).toHaveBeenCalledWith([failed.id]);
  });

  it("offers Replace all only with two or more taken, and passes both ids", async () => {
    const one = makeUpload("ws-1", { status: "taken", problem: "Exists." });
    setRows(one);
    const { unmount } = render(<UploadList workspaceId="ws-1" />);
    expect(
      screen.queryByRole("button", { name: "Replace all" }),
    ).not.toBeInTheDocument();
    unmount();

    const first = makeUpload("ws-1", { status: "taken", problem: "Exists." });
    const second = makeUpload("ws-1", { status: "taken", problem: "Exists." });
    setRows(first, second);
    render(<UploadList workspaceId="ws-1" />);
    await userEvent.click(screen.getByRole("button", { name: "Replace all" }));
    expect(vi.mocked(sendAgain)).toHaveBeenCalledWith(
      [first.id, second.id],
      true,
    );
  });

  it("Cancel on a row cancels just that upload", async () => {
    const waiting = makeUpload("ws-1", { path: "reports/a.txt" });
    setRows(waiting);
    render(<UploadList workspaceId="ws-1" />);
    await userEvent.click(
      screen.getByRole("button", { name: "Cancel reports/a.txt" }),
    );
    expect(vi.mocked(cancelUploads)).toHaveBeenCalledWith([waiting.id]);
  });
});

describe("UploadButton", () => {
  it("picking two files calls onPick with both", async () => {
    const onPick = vi.fn();
    render(<UploadButton onPick={onPick} />);
    const input = screen.getByLabelText("Files to upload");
    await userEvent.upload(input, [
      new File(["a"], "a.txt", { type: "text/plain" }),
      new File(["b"], "b.txt", { type: "text/plain" }),
    ]);
    expect(onPick).toHaveBeenCalledTimes(1);
    const files = onPick.mock.calls[0]?.[0] as File[];
    expect(files).toHaveLength(2);
    expect(files.map((f) => f.name)).toEqual(["a.txt", "b.txt"]);
  });
});
