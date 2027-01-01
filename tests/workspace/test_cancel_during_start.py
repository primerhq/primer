"""A cancel that arrives while the server is still starting a command ends what the command has started.

The command runs as soon as it is forked; asyncio then connects its pipes before it hands the process back. These tests
hold that step until the command has started a program of its own and the cancel has been sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from asyncio import base_subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from primer.common.process_group import _group_has_a_live_member
from primer.toolset.python_runner.runners import LocalHardenedRunner
from primer.workspace._locks import WorkspaceLockTable
from primer.workspace.local import backend as backend_module
from primer.workspace.local import pty_host
from primer.workspace.local.tools import exec_
from primer.workspace.local.workspace import LocalWorkspace
from primer.workspace.tool import ToolCallContext

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups")

# Writes its own pid (its group's id), starts a program that stays and writes "beat", and waits. Neither goes on a
# hang-up, as with nohup.
COMMAND = "trap '' HUP; echo $$ > pid; while :; do echo . >> beat; sleep 0.05; done & wait"
ARGV = ["/bin/sh", "-c", COMMAND]


@pytest.fixture
async def held_start(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncio.Event]:
    """asyncio still connecting a child that already runs, until the test sets the event."""
    real = base_subprocess.BaseSubprocessTransport._connect_pipes
    let_go = asyncio.Event()

    async def connect(transport, waiter) -> None:
        await let_go.wait()
        await real(transport, waiter)

    monkeypatch.setattr(base_subprocess.BaseSubprocessTransport, "_connect_pipes", connect)
    yield let_go
    # A failed test can leave a start unfinished, and closing the loop on one never returns.
    let_go.set()
    if rest := asyncio.all_tasks() - {asyncio.current_task()}:
        await asyncio.wait(rest, timeout=10)


def _as_if_confined(monkeypatch: pytest.MonkeyPatch, module: object) -> None:
    """Take *module* down its confined branch with nothing wrapped: what is under test is the start."""
    monkeypatch.setattr(module, "confinement_applies", lambda template: True)
    monkeypatch.setattr(module, "current_policy", lambda: None)
    monkeypatch.setattr(module, "confine", lambda command, **kw: ["/bin/sh", "-c", command] if kw["shell"] else command)
    monkeypatch.setattr(module, "confined_env", lambda env, **kw: env)
    monkeypatch.setattr(module, "prepare_workspace", lambda *a: None, raising=False)


def _end_the_program(root: Path) -> None:
    """Kill the command's group. The number is read from its file, so that this works when the wait for it failed."""
    with contextlib.suppress(OSError, ValueError):
        os.killpg(int((root / "pid").read_text()), signal.SIGKILL)


# ---- every place the server starts a command -----------------------------------------------------------------------


def _exec(root: Path, locks: WorkspaceLockTable):
    context = ToolCallContext.model_construct(
        workspace_id="w", session_id="s", agent_id="a", call_id="c", abort=asyncio.Event()
    )
    tool = exec_.Exec(root, locks=locks, strict=True)
    return tool.execute(exec_.ExecArgs(command=COMMAND, description="stays"), context)


def _run_as_program(root: Path, locks: WorkspaceLockTable, command: str = COMMAND, seconds: float = 60):
    (root / "stay.sh").write_text(command)
    workspace = SimpleNamespace(_root=root, _real_root=root.resolve(), _env={}, _template=None)
    return LocalWorkspace.diagnostic_exec(workspace, "/bin/sh stay.sh", timeout_seconds=seconds)


def _init_command(root: Path, locks: WorkspaceLockTable, command: str = COMMAND, seconds: float = 60):
    backend = SimpleNamespace(_subprocess_timeout_seconds=seconds)
    return backend_module.LocalWorkspaceBackend._run_init_command(backend, root, command, {}, template=None)


def _terminal(root: Path, locks: WorkspaceLockTable):
    return pty_host.LocalPtySession(root=root, cmd=ARGV).start()


def _python_tool(root: Path, locks: WorkspaceLockTable):
    runner = LocalHardenedRunner()
    runner._argv = lambda scratch: ["/bin/sh", "-c", f"cd '{root}'; {COMMAND}"]
    return runner.run({}, timeout_seconds=60)


SITES: dict[str, tuple[Callable, object]] = {
    "exec": (_exec, None),
    "exec-confined": (_exec, exec_),
    "run-as-program": (_run_as_program, None),
    "init-command": (_init_command, None),
    "init-command-confined": (_init_command, backend_module),
    "terminal": (_terminal, None),
    "python-tool": (_python_tool, None),
}


@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("site", SITES)
async def test_a_command_cancelled_while_it_starts_leaves_nothing_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_start: asyncio.Event, site: str, cancels: int
) -> None:
    start, confined = SITES[site]
    if confined is not None:
        _as_if_confined(monkeypatch, confined)
    locks = WorkspaceLockTable()
    task = asyncio.create_task(start(tmp_path, locks))
    try:
        async with asyncio.timeout(15):
            while not ((tmp_path / "beat").exists() and (tmp_path / "pid").read_text().strip()):
                assert not task.done(), task.result()
                await asyncio.sleep(0.01)
        group = int((tmp_path / "pid").read_text())

        for _ in range(cancels):
            task.cancel()
            for _ in range(5):  # let the task act on it: two sent together are one
                await asyncio.sleep(0)
        held_start.set()
        done, _ = await asyncio.wait([task], timeout=10)

        assert done, "the cancel has not returned: it waits on a program the command started"
        assert task.cancelled()
        assert not _group_has_a_live_member(group), "a program the command started is still running"
        if site.startswith("exec"):
            async with asyncio.timeout(2):
                async with locks.hold_scope(str(tmp_path.resolve())):
                    pass  # the write lock is free again
    finally:
        _end_the_program(tmp_path)
