"""Run a command in a workspace terminal and return all it wrote."""

from __future__ import annotations

import asyncio
from pathlib import Path

from primer.model.workspace import WorkspaceTemplate
from primer.workspace.local.pty_host import LocalPtySession

_END = "the-command-is-over"


async def run_in_terminal(root: Path, command: str, *, template: WorkspaceTemplate) -> str:
    """What ``command`` wrote, up to a last line of its shell.

    The shell waits until that line has been read: macOS may throw away what nobody has read yet when the last program
    on a terminal ends, and a test that looks for a word that must NOT be there would then pass on nothing.
    """
    session = LocalPtySession(root=root, template=template, cmd=["/bin/sh", "-c", f"{command}\necho {_END}\nread -r _"])
    await session.start()
    written = bytearray()

    async def read_to_the_last_line() -> None:
        async for chunk in session.output():
            written.extend(chunk)
            if _END.encode() in written:
                return

    try:
        await asyncio.wait_for(read_to_the_last_line(), timeout=30)
    finally:
        await session.close()
    text = written.decode(errors="replace").replace("\r", "")
    assert _END in text, f"the terminal closed before its last line was read: {text!r}"
    return text
