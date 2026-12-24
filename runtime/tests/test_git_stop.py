"""A git that runs too long is ended with everything it started, and git is never waited for on the event loop.

On another system the runtime is told it is on Windows and its jobs are faked. On Windows the jobs are real.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest

from primer_runtime import ops, process_group, state_inspect, winjob

ON_WINDOWS = sys.platform == "win32"


class _FakeJob:
    """What a job does, as far as these tests need it: it holds process numbers, and ending it kills them."""

    def __init__(self, *, kill_on_close: bool) -> None:
        self.pids: list[int] = []

    def add(self, pid: int) -> None:
        self.pids.append(pid)

    def terminate(self) -> None:
        for pid in self.pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def active(self) -> int:
        return 0

    def close(self) -> None:
        pass


@pytest.fixture
def jobs(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every job that is made, with the runtime on its Windows branches whatever this system is."""
    made: list = []

    class Recorded(winjob.Job if ON_WINDOWS else _FakeJob):
        ended = closed = False

        def __init__(self, *, kill_on_close: bool) -> None:
            super().__init__(kill_on_close=kill_on_close)
            made.append(self)

        def terminate(self) -> None:
            self.ended = True
            super().terminate()

        def close(self) -> None:
            self.closed = True
            super().close()

    monkeypatch.setattr(winjob, "Job", Recorded)
    if not ON_WINDOWS:
        monkeypatch.setattr(winjob, "resume", lambda pid: None)
        monkeypatch.setattr(winjob, "CREATION_FLAGS", 0)
        monkeypatch.setattr(ops, "WINDOWS", True)
        monkeypatch.setattr(process_group, "WINDOWS", True)
        monkeypatch.setattr(process_group, "winjob", winjob, raising=False)
    return made


def _hang(monkeypatch: pytest.MonkeyPatch, argument: str) -> None:
    """Every git that is given *argument* is a program that runs for 30 s instead."""
    real = asyncio.create_subprocess_exec

    async def start(*argv: str, **options: object) -> asyncio.subprocess.Process:
        if argv[0] == "git" and argument in argv:
            argv = (sys._base_executable, "-c", "import time; time.sleep(30)")
        return await real(*argv, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(ops, "_subprocess_timeout", lambda: 3.0)


async def _commit(root: pathlib.Path) -> dict:
    return await ops.state_commit({"files": {"a.txt": base64.b64encode(b"x").decode()}, "message": "one"}, str(root))


@pytest.mark.parametrize("argument", ["init", "config", "commit"])
async def test_a_slow_git_of_a_commit_is_ended_by_its_job(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, jobs: list, argument: str
) -> None:
    _hang(monkeypatch, argument)
    before = time.monotonic()

    with pytest.raises(ops.OpError, match="timed out"):
        await _commit(tmp_path)

    assert time.monotonic() - before < 20
    assert jobs and jobs[-1].ended and all(job.closed for job in jobs)


async def test_a_slow_git_of_an_inspection_is_ended_by_its_job(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, jobs: list
) -> None:
    sha = (await _commit(tmp_path))["sha"]
    _hang(monkeypatch, "--no-pager")

    with pytest.raises(ops.OpError, match="timed out"):
        await state_inspect.state_show_commit({"sha": sha}, str(tmp_path))

    assert jobs and jobs[-1].ended and all(job.closed for job in jobs)


async def test_git_is_asked_for_sh_off_the_event_loop(jobs: list, monkeypatch: pytest.MonkeyPatch) -> None:
    sh = winjob.find_sh() if ON_WINDOWS else "/bin/sh"

    def slow() -> str:
        time.sleep(0.5)  # a git that takes its time to say where it is
        return sh

    monkeypatch.setattr(winjob, "find_sh", slow)
    ticks: list[float] = []

    async def tick() -> None:
        while True:
            await asyncio.sleep(0.01)
            ticks.append(time.monotonic())

    ticking = asyncio.create_task(tick())
    try:
        # Two first commands at once: each gets a whole answer.
        running = await asyncio.gather(
            *(process_group.start_group(["echo", word], None, stdout=subprocess.PIPE) for word in ("one", "two"))
        )
    finally:
        ticking.cancel()

    assert len(ticks) >= 10
    assert [(await proc.communicate())[0].strip() for proc in running] == [b"one", b"two"]
    for proc in running:
        process_group.release_group(proc)
