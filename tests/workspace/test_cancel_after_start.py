"""A cancel that arrives while run-as-program or an init command is waiting for its command ends the command.

A job that a finished command left behind is left alone, as with the ``exec`` tool.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from primer.common.process_group import _group_has_a_live_member
from primer.model.except_ import SubprocessTimeoutError
from primer.workspace._locks import WorkspaceLockTable
from tests.workspace.test_cancel_during_start import (
    COMMAND,
    _as_if_confined,
    _end_the_program,
    _init_command,
    _run_as_program,
    backend_module,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups")

# Ends at once and leaves a program writing "beat" behind, which holds none of the command's pipes.
LEAVES_A_JOB = "echo $$ > pid; (while :; do echo . >> beat; sleep 0.05; done) >/dev/null 2>&1 &"
# The same, but the program holds the command's pipes, so the wait for the command does not end.
JOB_HOLDS_THE_PIPES = "echo $$ > pid; while :; do echo . >> beat; sleep 0.05; done &"

SITES: dict[str, tuple[Callable, object]] = {
    "run-as-program": (_run_as_program, None),
    "init-command": (_init_command, None),
    "init-command-confined": (_init_command, backend_module),
}


@pytest.fixture
def waiting(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Set when the command has been handed over and is being waited for."""
    waited_for = asyncio.Event()
    real = asyncio.subprocess.Process.communicate

    async def communicate(proc, input=None):
        waited_for.set()
        return await real(proc, input)

    monkeypatch.setattr(asyncio.subprocess.Process, "communicate", communicate)
    return waited_for


async def _program(root: Path) -> int:
    """Wait until the command's program runs, and give its group."""
    async with asyncio.timeout(15):
        while not ((root / "beat").exists() and (root / "pid").read_text().strip()):
            await asyncio.sleep(0.01)
    return int((root / "pid").read_text())


@pytest.mark.parametrize("site", SITES)
async def test_a_command_cancelled_after_its_start_leaves_nothing_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waiting: asyncio.Event, site: str
) -> None:
    start, confined = SITES[site]
    if confined is not None:
        _as_if_confined(monkeypatch, confined)
    task = asyncio.create_task(start(tmp_path, WorkspaceLockTable(), COMMAND))
    try:
        group = await _program(tmp_path)
        async with asyncio.timeout(15):
            await waiting.wait()

        task.cancel()
        done, _ = await asyncio.wait([task], timeout=10)

        assert done and task.cancelled()
        assert not _group_has_a_live_member(group), "a program the command started is still running"
    finally:
        _end_the_program(tmp_path)


@pytest.mark.parametrize("site", SITES)
async def test_a_job_a_finished_command_left_behind_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    start, confined = SITES[site]
    if confined is not None:
        _as_if_confined(monkeypatch, confined)
    try:
        async with asyncio.timeout(15):
            await start(tmp_path, WorkspaceLockTable(), LEAVES_A_JOB)
        group = await _program(tmp_path)

        assert _group_has_a_live_member(group), "the job the finished command left behind was killed"
    finally:
        _end_the_program(tmp_path)


@pytest.mark.parametrize("site", SITES)
async def test_a_timeout_also_ends_a_job_whose_shell_has_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    start, confined = SITES[site]
    if confined is not None:
        _as_if_confined(monkeypatch, confined)
    try:
        async with asyncio.timeout(15):
            if site == "run-as-program":
                assert (await start(tmp_path, WorkspaceLockTable(), JOB_HOLDS_THE_PIPES, 1.0)).exit_code == -1
            else:
                with pytest.raises(SubprocessTimeoutError, match="timed out"):
                    await start(tmp_path, WorkspaceLockTable(), JOB_HOLDS_THE_PIPES, 1.0)
        group = await _program(tmp_path)

        assert not _group_has_a_live_member(group), "a program the command started is still running"
    finally:
        _end_the_program(tmp_path)
