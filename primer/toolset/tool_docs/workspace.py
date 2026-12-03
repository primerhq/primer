"""The docs for the ``workspace`` toolset: the seven session file tools (batch 1).

All seven are written from the local backend handlers in
``primer/workspace/local/tools/`` (the sandbox backend implements the same
seven ids with the same arguments): the returns are the handler's result
text, and the error lines are the failures the handlers raise. Every
failure is a raised error the tool manager turns into plain error text
(no stamped type), so each doc names the closest glossary type for each
kind of failure and the example shows the answer's text. Paths are
relative to the workspace root and are refused when they resolve outside
it; the seven tools are always on for an agent bound to a workspace.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "ls": ToolDoc(
        purpose=(
            "List the contents of a workspace directory, one entry per "
            "line."
        ),
        when=(
            "Use when you need a directory listing; not for a file's "
            "contents (use ``read``) or for finding files by pattern "
            "(use ``glob``)."
        ),
        returns=(
            "one line per entry, ``<kind> <size> <mtime> <name>``: kind "
            "is ``f`` / ``d`` / ``l`` (file, directory, symlink), size in "
            "bytes (directories and symlinks report 0), mtime as UTC "
            "ISO-8601, sorted alphabetically. A recursive walk is capped "
            "at 1000 entries; a trailing line then notes it and the "
            "listing is partial, not exhaustive."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the directory does not exist",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the path is a file, not a directory, or it resolves "
                    "outside the workspace"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"path": "src"},
                returns=(
                    "f     2048 2026-12-03T10:02:11Z main.py\n"
                    "d          0 2026-12-01T08:00:00Z tests"
                ),
            ),
            ToolExample(
                args={"path": "missing-dir"},
                returns="error not-found: 'missing-dir' not found",
            ),
        ),
    ),
    "read": ToolDoc(
        purpose=(
            "Read a workspace file as numbered lines, a window at a "
            "time."
        ),
        when=(
            "Use when you need a file's text (or a line window of it); "
            "not for its metadata (use ``ls``) or for searching across "
            "files (use ``grep``). ``offset`` is the 0-indexed first "
            "line; ``pattern`` keeps only the window's matching lines, "
            "still numbered."
        ),
        returns=(
            "the window's lines, each prefixed with its 1-based line "
            "number (``     12→text``), at most 2000 lines and 50 KiB "
            "encoded (a cut names itself in a note). A binary file "
            "(NUL byte in its head) answers ``<binary file: N bytes>`` "
            "instead."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the file does not exist",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the path is a directory or resolves outside the "
                    "workspace, or the pattern is invalid or ran past "
                    "its match budget"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"path": "src/main.py", "offset": 0, "limit": 5},
                returns="the first 5 lines, numbered 1 to 5",
            ),
            ToolExample(
                args={"path": "src/main.py", "offset": 0, "limit": 2000, "pattern": "def "},
                returns="only the window's lines matching ``def ``, still numbered",
            ),
            ToolExample(
                args={"path": "no-such-file.py"},
                returns="error not-found: 'no-such-file.py' not found",
            ),
        ),
    ),
    "write": ToolDoc(
        purpose=(
            "Create or replace a workspace file with the given content."
        ),
        when=(
            "Use when you have a file's full new content; not for a "
            "targeted change (use ``edit``) or for reading it (use "
            "``read``). Overwriting an existing file you have not read "
            "in this session is refused; ``force`` skips that check, so "
            "use it sparingly. Parent directories are created on demand."
        ),
        returns=(
            "``wrote <bytes> bytes to <path>`` (a line-diff stat rides "
            "along in the result's metadata for the console chip)."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the file exists and was not read in this session; "
                    "read it first or pass force"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the path resolves outside the workspace, the target "
                    "is inside the workspace's git-internals directory "
                    "refused to writes, or mode is not octal"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"path": "notes/todo.md", "content": "- ship the docs\n"},
                returns="wrote 18 bytes to notes/todo.md",
            ),
            ToolExample(
                args={"path": "src/main.py", "content": "print('new')"},
                returns=(
                    "error conflict: refusing to overwrite 'src/main.py': "
                    "read it first or pass force=True"
                ),
            ),
        ),
    ),
    "edit": ToolDoc(
        purpose=(
            "Replace an exact substring in a workspace file and return "
            "the unified diff."
        ),
        when=(
            "Use when you want a targeted change to a file you have read; "
            "not for replacing the whole file (use ``write``). "
            "``old_string`` must occur exactly once unless "
            "``replace_all`` is set; the file's line endings are kept."
        ),
        returns=(
            "the unified diff of the change (``--- path`` / ``+++ path`` "
            "hunks), or empty when the replacement changed nothing "
            "visible."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the file does not exist",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "old_string is empty, identical to new_string, not "
                    "found, or non-unique without replace_all; the path "
                    "is a directory, outside the workspace, or inside "
                    "the git-internals directory; the file is not UTF-8 "
                    "text"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "path": "config.yaml",
                    "old_string": "timeout: 30",
                    "new_string": "timeout: 60",
                },
                returns="a unified diff with one changed line",
            ),
            ToolExample(
                args={
                    "path": "config.yaml",
                    "old_string": "host:",
                    "new_string": "host: example.com",
                },
                returns=(
                    "error bad-request: old_string is non-unique in "
                    "'config.yaml' (3 occurrences); pass replace_all=true"
                ),
            ),
        ),
    ),
    "glob": ToolDoc(
        purpose=(
            "Find workspace files matching a glob pattern, newest first."
        ),
        when=(
            "Use when you need file paths by name pattern (for example "
            "every ``*.py`` under ``src``); not for their contents (use "
            "``grep``) or for a directory's entries (use ``ls``)."
        ),
        returns=(
            "one matching path per line, relative to the workspace root, "
            "sorted by modification time newest first (at most 250 per "
            "call; ``limit`` null for no cap, ``offset`` skips leading "
            "matches). Matches outside the workspace (a symlink leading "
            "out) are dropped."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the search root does not exist",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the search root is not a directory, the pattern is "
                    "invalid (an absolute path or a malformed glob), or "
                    "the root resolves outside the workspace"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"pattern": "**/*.py", "path": "src"},
                returns="the matching .py paths, one per line",
            ),
            ToolExample(
                args={"pattern": "docs/**"},
                returns="error not-found: 'docs' not found",
            ),
        ),
    ),
    "grep": ToolDoc(
        purpose=(
            "Search workspace files for lines matching a regular "
            "expression."
        ),
        when=(
            "Use when you need to find content across files (or within "
            "one: point ``path`` at a file); not for file names (use "
            "``glob``). Binary files are skipped. ``context`` lines "
            "around each match are honoured only in content mode."
        ),
        returns=(
            "per ``output_mode``: ``files_with_matches`` (the default) one "
            "matching path per line; ``content`` lines of "
            "``<path>:<line>:<text>`` with the context lines; ``count`` "
            "lines of ``<path>:<n>``. At most 250 output lines (the cap "
            "marks the result truncated); a match budget bounds the "
            "pattern's time."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the path to search does not exist",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the pattern is invalid or ran past its match budget "
                    "(the answer names the cause), or the path resolves "
                    "outside the workspace"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"pattern": "TODO", "path": "src", "output_mode": "content"},
                returns="src/main.py:12: TODO finish the retry loop",
            ),
            ToolExample(
                args={"pattern": "(", "path": "src"},
                returns=(
                    "error bad-request: grep stopped at src/main.py line "
                    "412: one search ran past the 2 s per-search bound. "
                    "Simplify the pattern."
                ),
            ),
        ),
    ),
    "exec": ToolDoc(
        purpose=(
            "Run a shell command in the workspace and return its exit "
            "code and streams."
        ),
        when=(
            "Use when a task needs a real command (a build, a test "
            "run, a git action); not for reading files (use ``read``) "
            "or for quick arithmetic (use the misc toolset's "
            "``calculate``). ``check`` makes a non-zero exit fail the "
            "call; by default a failing command answers normally and "
            "its exit code shows in the output. ``access`` declares "
            "filesystem intent: ``write`` (the default) serializes "
            "writes against same-directory writers; ``read`` stays parallel."
        ),
        returns=(
            "``<exit code>`` then stdout then stderr; each stream keeps "
            "its first 40 KiB and last 10 KiB with an omission marker "
            "between (the result is marked truncated when bytes were "
            "omitted). The command runs with a sanitized environment "
            "(no API keys or credentials) and a hard timeout "
            "(default 120 s)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the workdir does not exist",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the command timed out (the process group is killed), "
                    "check is set and the exit code is non-zero, "
                    "background is set (not supported yet), or the "
                    "workdir is not a directory or resolves outside the "
                    "workspace"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "command": "pytest -q tests/",
                    "description": "run the test suite",
                },
                returns="0\n12 passed in 3.2s\n",
            ),
            ToolExample(
                args={
                    "command": "make build",
                    "description": "build the project",
                    "check": True,
                },
                returns=(
                    "error bad-request: 'make build' exited 2: "
                    "src/main.c:14: error: implicit declaration"
                ),
            ),
        ),
    ),
}
