import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { notifySuccess } from "@/lib/notify";
import { FileTable } from "./FileTable";
import type { StoredFile, StoredItem } from "./use-stored-files";

vi.mock("@/lib/notify", () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
}));

function storedFile(path: string): StoredFile {
  return {
    path,
    size: 2048,
    mime_type: "application/pdf",
    sha256: "0".repeat(64),
    link: `/files/ws-1/${path}`,
    created_at: "2026-12-20T10:00:00Z",
    updated_at: "2026-12-20T10:00:00Z",
  };
}

function renderTable(props: Partial<Parameters<typeof FileTable>[0]> = {}) {
  const folders = props.folders ?? ["reports/may"];
  const files = props.files ?? [storedFile("reports/may/summary.pdf")];
  const canWrite = props.canWrite ?? false;
  const onMove = props.onMove ?? vi.fn();
  const onDelete = props.onDelete ?? vi.fn();
  render(
    <MemoryRouter>
      <FileTable
        workspaceId="ws-1"
        folders={folders}
        files={files}
        canWrite={canWrite}
        onMove={onMove}
        onDelete={onDelete}
        {...props}
      />
    </MemoryRouter>,
  );
  return { onMove, onDelete };
}

describe("FileTable", () => {
  it("links a folder to the folder's files page", () => {
    renderTable();
    const link = screen.getByRole("link", { name: "may" });
    expect(link).toHaveAttribute("href", "/platform/files/ws-1/reports/may");
  });

  it("opens a file link in a new tab", () => {
    const file = storedFile("reports/may/summary.pdf");
    renderTable({ files: [file] });
    const link = screen.getByRole("link", { name: "summary.pdf" });
    expect(link).toHaveAttribute("href", file.link);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noreferrer");
  });

  it("shows Copy link to a reader, no Rename or Delete, and folders have no menu", async () => {
    const user = userEvent.setup();
    renderTable({ canWrite: false });

    const fileTrigger = screen.getByRole("button", {
      name: "Actions for summary.pdf",
    });
    await user.click(fileTrigger);
    expect(screen.getByRole("menuitem", { name: "Copy link" })).toBeTruthy();
    expect(
      screen.queryByRole("menuitem", { name: "Rename or move" }),
    ).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Delete" })).toBeNull();

    await user.keyboard("{Escape}");
    expect(
      screen.queryByRole("button", { name: "Actions for may" }),
    ).toBeNull();
  });

  it("copies the full address on Copy link", async () => {
    // userEvent.setup() puts its own clipboard in place, so it comes first.
    const user = userEvent.setup();
    const writeText = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockResolvedValue(undefined);
    const file = storedFile("reports/may/summary.pdf");
    renderTable({ files: [file] });

    await user.click(
      screen.getByRole("button", { name: "Actions for summary.pdf" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Copy link" }));

    expect(writeText).toHaveBeenCalledWith(window.location.origin + file.link);
    await vi.waitFor(() =>
      expect(notifySuccess).toHaveBeenCalledWith("Link copied"),
    );
  });

  it("deleting a folder passes the folder item with kind folder", async () => {
    const user = userEvent.setup();
    const { onDelete } = renderTable({ canWrite: true });

    await user.click(screen.getByRole("button", { name: "Actions for may" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));

    const expected: StoredItem = { path: "reports/may", kind: "folder" };
    expect(onDelete).toHaveBeenCalledWith(expected);
  });
});
