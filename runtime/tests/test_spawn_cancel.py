"""A cancel that arrives while a command is still being started ends what the command has started.

The command runs as soon as it is forked; asyncio then connects its pipes before it hands the process back. These tests
hold that step until the command has started a program of its own and the stop has been asked for.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import signal
import sys
from asyncio import base_subprocess
from collections.abc import AsyncIterator, Callable

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from primer_runtime.exec import ExecRegistry, start_exec
from primer_runtime.locks import WorkspaceLockTable
from primer_runtime.process_group import _group_has_a_live_member
from primer_runtime.server import _KEY_LIVE_SOCKETS, PROTOCOL_VERSION, build_app

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups; on Windows a command starts suspended")

# Writes its own pid (its group's id), starts a program that stays and writes "beat", and waits for it.
_PROGRAM = "echo $$ > pid; {prefix}while :; do echo . >> beat; sleep 0.05; done{suffix} & "


def _sh(script: str) -> list[str]:
    return ["/bin/sh", "-c", script]


# Neither goes on a hang-up, as with nohup.
COMMAND = _sh("trap '' HUP; " + _PROGRAM.format(prefix="", suffix="") + "wait")
# Ends on a hang-up, which is what closing a terminal sends.
PLAIN = _sh(_PROGRAM.format(prefix="", suffix="") + "wait")
# Stays through a SIGTERM too: the shell notes it in "termed" and goes on waiting.
STUBBORN = _sh(
    "trap 'echo x > termed' TERM; trap '' HUP; "
    + _PROGRAM.format(prefix="(trap '' TERM; ", suffix=")")
    + "while :; do wait; done"
)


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


@pytest.fixture
async def group(tmp_path: pathlib.Path) -> AsyncIterator[Callable]:
    """``await group()`` waits until the command's program runs and gives the group; the group is killed afterwards."""

    async def running() -> int:
        await _until(lambda: (tmp_path / "beat").exists() and (tmp_path / "pid").read_text().strip())
        pgid = int((tmp_path / "pid").read_text())
        assert _group_has_a_live_member(pgid)
        return pgid

    yield running
    # The number is read from the command's file, so that its program ends too when the wait for it failed.
    with contextlib.suppress(OSError, ValueError):
        os.killpg(int((tmp_path / "pid").read_text()), signal.SIGKILL)


async def _until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(15):
        while not condition():
            await asyncio.sleep(0.01)


async def _taken() -> None:
    """Let a task act on a cancel before the next one is sent: two sent together are one."""
    for _ in range(5):
        await asyncio.sleep(0)


async def _drop(frame: str) -> None:
    pass


def _exec(root: pathlib.Path, cmd: list[str]) -> asyncio.Task[None]:
    return start_exec(1, {"cmd": cmd}, str(root), WorkspaceLockTable(), _drop, ExecRegistry())


# ---- the two ops ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("cancels", [1, 2])
async def test_an_exec_cancelled_while_it_starts_leaves_nothing_running(
    tmp_path: pathlib.Path, held_start: asyncio.Event, group: Callable, cancels: int
) -> None:
    task = _exec(tmp_path, COMMAND)
    pgid = await group()

    for _ in range(cancels):
        task.cancel()
        await _taken()
    held_start.set()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(20):
            await task

    assert not _group_has_a_live_member(pgid), "a program the command started is still running"


async def test_a_second_cancel_while_the_group_is_being_stopped_leaves_nothing_running(
    tmp_path: pathlib.Path, held_start: asyncio.Event, group: Callable
) -> None:
    task = _exec(tmp_path, STUBBORN)
    pgid = await group()

    task.cancel()
    held_start.set()
    await _until((tmp_path / "termed").exists)  # the stop is under way
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(20):
            await task

    await _until(lambda: not _group_has_a_live_member(pgid))  # the kill is sent and not waited for


@pytest.mark.parametrize("cancels", [1, 2])
async def test_a_terminal_cancelled_while_it_starts_leaves_nothing_running_or_open(
    tmp_path: pathlib.Path, held_start: asyncio.Event, group: Callable, monkeypatch: pytest.MonkeyPatch, cancels: int
) -> None:
    import fcntl  # these three need what Windows does not have
    import pty

    from primer_runtime.pty_op import PtyRegistry, start_pty

    opened: list[tuple[int, int]] = []
    real = pty.openpty
    monkeypatch.setattr(pty, "openpty", lambda: opened.append(real()) or opened[-1])
    task = start_pty(1, {"cmd": COMMAND}, str(tmp_path), _drop, PtyRegistry())
    pgid = await group()

    for _ in range(cancels):
        task.cancel()
        await _taken()
    held_start.set()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(20):
            await task

    assert not _group_has_a_live_member(pgid), "a program the command started is still running"
    for fd in opened[0]:
        # Not fstat: on macOS it refuses a terminal whose session is over although the descriptor is still open.
        with pytest.raises(OSError):
            fcntl.fcntl(fd, fcntl.F_GETFD)


# ---- as a client stops them ----------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _connected(root: pathlib.Path) -> AsyncIterator[tuple[aiohttp.ClientWebSocketResponse, set]]:
    """A runtime serving *root*, a client that has said hello, and the runtime's live connections."""
    app = build_app(token="abc123", workspace_root=str(root))
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        async with session.ws_connect(server.make_url("/"), headers={"Authorization": "Bearer abc123"}) as ws:
            await ws.send_json({"req_id": 0, "op": "hello", "args": {"protocol": PROTOCOL_VERSION, "client": "test/0"}})
            assert (await ws.receive_json(timeout=5))["ok"] is True
            yield ws, app[_KEY_LIVE_SOCKETS]


async def _cancel_op(ws: aiohttp.ClientWebSocketResponse, op: str) -> None:
    """Send *op* for request 1 and wait for the runtime's answer to it."""
    await ws.send_json({"req_id": 2, "op": op, "args": {"target_req_id": 1}})
    assert (await ws.receive_json(timeout=5))["ok"] is True


@pytest.mark.parametrize("stops", [("cancel",), ("close",), ("cancel", "close")], ids="+".join)
async def test_an_exec_a_client_stops_while_it_starts_leaves_nothing_running(
    tmp_path: pathlib.Path, held_start: asyncio.Event, group: Callable, stops: tuple[str, ...]
) -> None:
    async with _connected(tmp_path) as (ws, live):
        await ws.send_json({"req_id": 1, "op": "exec", "args": {"cmd": COMMAND}})
        pgid = await group()

        for stop in stops:
            if stop == "cancel":
                await _cancel_op(ws, "exec_cancel")
            else:
                await ws.close()
                await _until(lambda: not live)  # the runtime has cancelled what the connection ran
            await _taken()
        held_start.set()

        await _until(lambda: not _group_has_a_live_member(pgid))


@pytest.mark.parametrize("stop", ["cancel", "close"])
async def test_a_terminal_a_client_closes_while_it_starts_is_hung_up(
    tmp_path: pathlib.Path, held_start: asyncio.Event, group: Callable, stop: str
) -> None:
    async with _connected(tmp_path) as (ws, live):
        await ws.send_json({"req_id": 1, "op": "pty_open", "args": {"cmd": PLAIN}})
        pgid = await group()

        if stop == "cancel":
            await _cancel_op(ws, "pty_close")
        else:
            await ws.close()
            await _until(lambda: not live)
        held_start.set()

        await _until(lambda: not _group_has_a_live_member(pgid))
