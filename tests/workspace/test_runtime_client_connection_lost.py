"""A command, a download or a request cut by a lost connection says so.

Before, a cut command read as a finished one with exit code -1 and no output, a cut archive as a whole one, and any other
request failed with an error the API did not know: a bare 500.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace

import pytest
from aiohttp import web

from primer.model.except_ import WorkspaceUnreachableError
from primer.toolset.python_runner.runners import SandboxRunner
from primer.workspace.local.tools.exec_ import ExecArgs
from primer.workspace.runtime.protocol import ErrorCode, OpName
from primer.workspace.runtime.runtime_client import ConnectionLost, RuntimeClient
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError
from primer.workspace.runtime.ws_sandbox import WSSandbox
from primer.workspace.sandbox.state import SandboxStateRepo
from primer.workspace.sandbox.tools.exec_ import SandboxExec
from primer.workspace.sandbox.workspace import SandboxWorkspace

_CHUNK = base64.b64encode(b"first part").decode()


class _Runtime:
    """Answers hello, sends the first output of a command or an archive (any other request gets no answer) and, unless
    ``cut`` is off, drops the socket."""

    def __init__(self) -> None:
        self.cut = True
        self.sent_a_chunk = asyncio.Event()

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            frame = json.loads(message.data)
            req_id = frame["req_id"]
            if frame["op"] == OpName.HELLO:
                await ws.send_json({"req_id": req_id, "ok": True, "result": {"protocol": "1.10"}})
                continue
            if frame["op"] == OpName.EXEC:
                await ws.send_json({"req_id": req_id, "event": "stdout", "data": {"data_b64": _CHUNK}})
            elif frame["op"] == OpName.ARCHIVE:
                await ws.send_json({"req_id": req_id, "event": "chunk", "data_b64": _CHUNK})
            elif frame["op"] == OpName.HEALTH:
                continue
            self.sent_a_chunk.set()
            if self.cut:
                request.transport.close()  # the TCP connection goes, with no WebSocket goodbye
                break
        return ws


@pytest.fixture
async def world() -> AsyncIterator[tuple[_Runtime, RuntimeClient]]:
    runtime = _Runtime()
    app = web.Application()
    app.router.add_get("/", runtime.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    host, port = runner.addresses[0]
    client = RuntimeClient(url=f"ws://{host}:{port}/", token="t")
    await client.connect()
    yield runtime, client
    await client.aclose()
    await runner.cleanup()


async def test_a_command_cut_after_its_first_output_says_the_connection_was_lost(world) -> None:
    _, client = world
    with pytest.raises(RuntimeOpError) as caught:
        await asyncio.wait_for(client.exec("make"), timeout=5)
    assert caught.value.code == ErrorCode.EPROTOCOL
    assert isinstance(caught.value, WorkspaceUnreachableError)  # so it is a tool error or a 503, never a crash
    assert "before the command finished" in str(caught.value) and "may still be running" in str(caught.value)


async def test_an_archive_cut_half_way_is_not_taken_for_a_whole_one(world) -> None:
    _, client = world
    chunks: list[bytes] = []
    with pytest.raises(WorkspaceUnreachableError, match="before the archive was complete"):
        async with asyncio.timeout(5):
            async for chunk in client.archive(["/workspace"]):
                chunks.append(chunk)
    assert chunks == [b"first part"]


async def test_an_aborted_command_still_returns_a_result(world) -> None:
    runtime, client = world
    runtime.cut = False
    abort = asyncio.Event()
    task = asyncio.create_task(client.exec("make", abort=abort))
    await asyncio.wait_for(runtime.sent_a_chunk.wait(), timeout=5)
    abort.set()
    assert (await asyncio.wait_for(task, timeout=5)).exit_code == -1


async def _exec_tool(sandbox: WSSandbox) -> None:
    tool = SandboxExec(sandbox, workspace_root="/workspace")
    await tool.execute(ExecArgs(command="make", description="build"), SimpleNamespace(abort=None))


async def _python_tool(sandbox: WSSandbox) -> None:
    await SandboxRunner(sandbox).run({}, timeout_seconds=5)


async def _mkdir(sandbox: WSSandbox) -> None:
    await sandbox.make_dir("/workspace/made-up")


async def _diagnostic(sandbox: WSSandbox) -> None:
    workspace = SimpleNamespace(_sandbox=sandbox, _workspace_root="/workspace")
    await SandboxWorkspace.diagnostic_exec(workspace, ["whoami"])


@pytest.mark.parametrize("caller", [_exec_tool, _python_tool, _mkdir, _diagnostic])
async def test_each_caller_of_a_cut_command_gets_the_reason(
    world, caller: Callable[[WSSandbox], Awaitable[None]]
) -> None:
    _, client = world
    sandbox = WSSandbox(runtime_client=client, container_id="c1")
    with pytest.raises(WorkspaceUnreachableError, match="before the command finished"):
        await asyncio.wait_for(caller(sandbox), timeout=5)


_REQUESTS: dict[OpName, tuple[Callable[[RuntimeClient], Awaitable[object]], bool]] = {
    # the call, and whether it asks for a change
    OpName.STATE_COMMIT: (lambda c: c.state_commit(files={"sessions/s/messages.jsonl": b"x"}, deletes=[], message="m"), True),
    OpName.WRITE_FILE: (lambda c: c.write_file("made-up.txt", b"x"), True),
    OpName.STATE_HISTORY: (lambda c: c.state_history(), False),
    OpName.READ_FILE: (lambda c: c.read_file("made-up.txt"), False),
}


@pytest.mark.parametrize("op", list(_REQUESTS))
async def test_a_request_waiting_when_the_link_drops_says_what_was_lost(world, op: OpName) -> None:
    _, client = world
    call, changes = _REQUESTS[op]
    with pytest.raises(ConnectionLost) as caught:
        await asyncio.wait_for(call(client), timeout=5)
    assert isinstance(caught.value, WorkspaceUnreachableError) and caught.value.code == ErrorCode.EPROTOCOL
    text = str(caught.value)
    assert text.startswith("Connection lost") and op.value in text, text
    assert ("may still have been made" in text) is changes, text


async def test_closing_the_client_fails_a_waiting_request_the_same_way(world) -> None:
    runtime, client = world
    runtime.cut = False
    waiting = asyncio.create_task(client.write_file("made-up.txt", b"x"))
    await asyncio.wait_for(runtime.sent_a_chunk.wait(), timeout=5)
    await client.aclose()
    with pytest.raises(ConnectionLost, match="Client closed.*may still have been made"):
        await asyncio.wait_for(waiting, timeout=5)
    with pytest.raises(ConnectionLost, match="Client closed") as caught:
        await client.read_file("made-up.txt")
    assert "may still" not in str(caught.value)  # it never went out


@pytest.mark.parametrize("error", [ConnectionResetError("Cannot write to closing transport"), None])
async def test_a_request_that_could_not_be_sent_is_a_lost_connection_too(world, error) -> None:
    _, client = world

    class _Socket:
        closed = error is None

        async def send_str(self, _text: str) -> None:
            raise error

        async def close(self) -> None:
            pass

    client._ws = _Socket()  # type: ignore[assignment]
    with pytest.raises(ConnectionLost, match="Connection lost|Not connected"):
        await asyncio.wait_for(client.read_file("made-up.txt"), timeout=5)


async def test_the_state_history_reads_a_lost_link_as_unreachable_not_as_an_invalid_request(world) -> None:
    _, client = world
    client._negotiated_version = "1.8"
    repo = SandboxStateRepo(
        WSSandbox(runtime_client=client, container_id="c1"), state_path="/workspace/.state", workspace_id="ws-1"
    )
    with pytest.raises(ConnectionLost):
        await asyncio.wait_for(repo.history(), timeout=10)
    client._negotiated_version = "1.8"
    with pytest.raises(ConnectionLost):
        await asyncio.wait_for(repo.show_commit("a" * 40), timeout=10)
