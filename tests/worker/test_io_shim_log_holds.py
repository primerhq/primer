"""Whether lines whose write got no answer are in the session's log."""

from __future__ import annotations

import pytest

from primer.model.except_ import NotFoundError
from primer.worker.io_shim import _WorkspaceIOShim
from tests._support.segmented_io import ListsFiles

SID = "s1"


def _record(n: int) -> bytes:
    return b'{"seq": %d, "kind": "MESSAGE", "text": "%s"}\n' % (n, b"x" * n)


class _Workspace(ListsFiles):  # noqa: SLF001 -- ListsFiles is a mixin over ``files``
    """A workspace handle with a session log of ``lines`` records at ``.state/sessions/s1/messages.jsonl``."""

    state_path = ".state"

    def __init__(self, lines: list[bytes] | None = None):
        self.files = {
            ".state/sessions/s1/messages.jsonl": b"".join(lines if lines is not None else [_record(n) for n in range(50)]),
        }

    async def read_file(self, path: str) -> bytes:
        if path not in self.files:
            raise NotFoundError(f"{path!r} not found")
        return self.files[path]


class _Registry:
    def __init__(self, workspace):
        self._workspace = workspace

    async def get_workspace(self, workspace_id: str):
        return self._workspace


def _shim(workspace) -> _WorkspaceIOShim:
    shim = _WorkspaceIOShim(_Registry(workspace))
    shim.register_session(SID, "w1")
    return shim


@pytest.mark.asyncio
async def test_lines_at_the_end_of_the_log_are_found_and_others_are_not() -> None:
    ws = _Workspace()
    shim = _shim(ws)
    log = ws.files[".state/sessions/s1/messages.jsonl"]

    at_the_end = log.splitlines(keepends=True)[-2:]
    assert await shim.log_holds(SID, b"".join(at_the_end)) is True

    not_there = _record(10_000) + _record(10_001)
    assert await shim.log_holds(SID, not_there) is False


@pytest.mark.asyncio
async def test_a_session_without_a_log_holds_nothing() -> None:
    ws = _Workspace([])
    del ws.files[".state/sessions/s1/messages.jsonl"]    # the workspace raises NotFoundError for the log
    shim = _shim(ws)

    assert await shim.log_holds(SID, _record(1)) is False
