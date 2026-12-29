"""Docs for the ``stored_files`` toolset: files kept with a workspace in the object store, apart from the files on its disk."""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_FILE = (
    '{path: "reports/may.pdf", size: 48213, mime_type: "application/pdf", updated_at: "2026-05-31T09:00:00Z", '
    'link: "/files/ws-1/reports/may.pdf"}'
)
_COPIED = "for a folder `{copied, failed: [{path, reason}]}`, going on when one file fails"

DOCS: dict[str, ToolDoc] = {
    "list_files": ToolDoc(
        purpose="List the files kept with a workspace: results that stay when its machine is stopped or replaced, each with a link.",
        when=(
            "Use when you need to see what is stored or to find a path. These files are separate from the ones on the workspace's disk, "
            "which `ls` lists. Every tool here works on the run's own workspace unless you pass workspace_id, and the files go when the "
            "workspace is deleted."
        ),
        returns="`{next_cursor, folders, files: [{path, size, mime_type, updated_at, link}]}`; folders only on the first page.",
        examples=(
            ToolExample(args={"under": "reports"}, returns=f'{{next_cursor: null, folders: ["reports/2025"], files: [{_FILE}]}}'),
        ),
    ),
    "read_file": ToolDoc(
        purpose="Read the text of a stored file, by lines.",
        when=(
            "Use when you need what a stored text file says. For a file on the workspace's disk use `read`; to work on a stored file with "
            "commands, or when it is not text, use copy_to_workspace."
        ),
        returns=(
            "`{path, size, offset, lines, next_offset, content}`, about 40 KB at a time. Pass next_offset as offset to go on; it is null "
            "at the end. A single line longer than that is cut, and `line_cut` is then true."
        ),
        errors=(ToolErrorDoc(type="bad-request", meaning="also that the file is not text; the message gives its type and size"),),
        examples=(
            ToolExample(
                args={"path": "notes/plan.md", "limit": 2},
                returns='{path: "notes/plan.md", size: 912, offset: 0, lines: 2, next_offset: 2, content: "# Plan\\n\\n"}',
            ),
        ),
    ),
    "write_file": ToolDoc(
        purpose="Keep a text you write yourself as a stored file, replacing the one at that path.",
        when=(
            "Use when the user should be able to open or keep what you wrote. For a file that is already on the workspace's disk use "
            "copy_from_workspace: it is faster and takes any type and size. Work in progress belongs on the disk."
        ),
        returns="`{path, size, mime_type, updated_at, link}`.",
        errors=(ToolErrorDoc(type="conflict", meaning="the path is a folder, lies in a file, or is taken with overwrite false"),),
        examples=(
            ToolExample(
                args={"path": "notes/plan.md", "content": "# Plan\n\nShip it.\n"},
                returns=(
                    '{path: "notes/plan.md", size: 17, mime_type: "text/markdown", updated_at: "2026-05-31T09:00:00Z", '
                    'link: "/files/ws-1/notes/plan.md"}'
                ),
            ),
        ),
    ),
    "copy_from_workspace": ToolDoc(
        purpose="Copy a file or a folder from the workspace's disk to its stored files.",
        when=(
            "Use when a result on the disk (a report, an image, a build) should be kept or shared by link. The bytes do not pass through you, "
            "so size and type do not matter. Symbolic links and primer's own files are left out of a folder."
        ),
        returns=f"for a file `{{path, size, mime_type, updated_at, link}}`; {_COPIED}.",
        errors=(ToolErrorDoc(type="conflict", meaning="the path is a folder, lies in a file, or is taken with overwrite false"),),
        examples=(
            ToolExample(args={"src": "out/may.pdf", "dst": "reports/may.pdf"}, returns=_FILE),
            ToolExample(
                args={"src": "out", "dst": "reports/2026"},
                returns='{copied: 11, failed: [{path: "out/raw.bin", reason: "cannot read \'out/raw.bin\': Permission denied"}]}',
            ),
        ),
    ),
    "copy_to_workspace": ToolDoc(
        purpose="Copy a stored file or folder to the workspace's disk, replacing files that are there.",
        when=(
            "Use when commands need a stored file, or when it is not text. The copy on the disk is a separate file: bring changes back with "
            "copy_from_workspace."
        ),
        returns=f"for a file `{{path, size}}`; {_COPIED}.",
        examples=(ToolExample(args={"src": "data/sales.xlsx", "dst": "in/sales.xlsx"}, returns='{path: "in/sales.xlsx", size: 88120}'),),
    ),
    "move_file": ToolDoc(
        purpose="Move or rename a stored file, or a folder with everything in it, at once or not at all.",
        when="Use when a stored file should have another path. Links to the old path stop working, so give the user the new one.",
        returns="`{moved}`, how many files moved.",
        errors=(ToolErrorDoc(type="conflict", meaning="something is at dst already; delete it first or choose another path"),),
        examples=(ToolExample(args={"src": "reports/may.pdf", "dst": "archive/may.pdf"}, returns="{moved: 1}"),),
    ),
    "delete_file": ToolDoc(
        purpose="Delete a stored file, or a folder with everything in it.",
        when="Use when a stored file is not needed any more. It cannot be undone, and its link stops working.",
        returns="`{deleted}`, how many files were deleted.",
        errors=(ToolErrorDoc(type="bad-request", meaning="also that the path is a folder and recursive is not set"),),
        examples=(ToolExample(args={"path": "drafts", "recursive": True}, returns="{deleted: 7}"),),
    ),
    "get_file_link": ToolDoc(
        purpose="Get the link of a stored file.",
        when=(
            "Use when the user should open a stored file and you do not have its link: writing, copying and listing answer it too. It is a "
            "path on this primer server; give it to the user as it is. It opens for anyone who is signed in and may read the workspace."
        ),
        returns="`{path, link}`.",
        examples=(ToolExample(args={"path": "reports/may.pdf"}, returns='{path: "reports/may.pdf", link: "/files/ws-1/reports/may.pdf"}'),),
    ),
}
