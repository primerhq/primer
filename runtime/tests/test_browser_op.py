"""The browser ops of the runtime, against the stand-in for the tool's live server."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestServer

from primer_runtime import browser_files, browser_op
from primer_runtime.protocol import PROTOCOL_VERSION
from primer_runtime.server import build_app
from tests._support.agent_browser import FakeBrowser

unix_only = pytest.mark.skipif(sys.platform == "win32", reason="the runtime shows no browser off POSIX")

_WAIT_S = 10


class _Runtime:
    """One connection to the runtime; what arrives for another request is kept for it."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, root: Path) -> None:
        self.ws, self.root = ws, root
        self._last = 0
        self._kept: dict[int, list[dict[str, Any]]] = {}

    async def send(self, op: str, **args: Any) -> int:
        self._last += 1
        await self.ws.send_json({"req_id": self._last, "op": op, "args": args})
        return self._last

    async def receive(self, req_id: int) -> dict[str, Any]:
        while not self._kept.get(req_id):
            frame = await asyncio.wait_for(self.ws.receive_json(), _WAIT_S)
            self._kept.setdefault(frame["req_id"], []).append(frame)
        return self._kept[req_id].pop(0)

    async def ask(self, op: str, **args: Any) -> dict[str, Any]:
        return await self.receive(await self.send(op, **args))

    async def said(self, stream: int) -> dict[str, Any]:
        """The next message of the browser on ``stream``."""
        frame = await self.receive(stream)
        assert frame["event"] == "message", frame
        return json.loads(frame["data"]["text"])

    async def watch(self, session: str = "s-1") -> int:
        stream = await self.send("browser_open", session=session)
        assert (await self.receive(stream))["event"] == "browser_open"
        assert (await self.said(stream))["type"] == "status"
        return stream

    async def stdout(self, command: str, **args: Any) -> str:
        """What a shell command prints."""
        run = await self.send("exec", cmd=["/bin/sh", "-c", command], **args)
        out = b""
        while (frame := await self.receive(run))["event"] != "exit":
            if frame["event"] == "stdout":
                out += base64.b64decode(frame["data"]["data_b64"])
        return out.decode()


@pytest.fixture
def sockets(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "sockets"
    folder.mkdir()
    monkeypatch.setenv("AGENT_BROWSER_SOCKET_DIR", str(folder))
    return folder


@pytest_asyncio.fixture
async def runtime(tmp_path) -> AsyncIterator[_Runtime]:
    root = tmp_path / "ws"
    root.mkdir()
    server = TestServer(build_app(token="t", workspace_root=str(root)))
    await server.start_server()
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(server.make_url("/"), headers={"Authorization": "Bearer t"}) as ws,
        ):
            connection = _Runtime(ws, root)
            assert (await connection.ask("hello", protocol=PROTOCOL_VERSION))["ok"]
            yield connection
    finally:
        await server.close()


@pytest_asyncio.fixture
async def tool(sockets) -> AsyncIterator[FakeBrowser]:
    async with FakeBrowser() as fake:
        fake.write_port_file(sockets, "s-1")
        yield fake


async def _until(there: Callable[[], object]) -> None:
    async with asyncio.timeout(_WAIT_S):
        while not there():
            await asyncio.sleep(0.01)


def _browser_tasks() -> list[asyncio.Task[Any]]:
    return [
        task for task in asyncio.all_tasks()
        if getattr(getattr(task.get_coro(), "cr_code", None), "co_filename", None) == browser_op.__file__
    ]


@pytest.mark.asyncio
async def test_a_browser_is_there_only_where_the_tools_files_name_one(runtime, sockets) -> None:
    assert (await runtime.ask("browser_answers", session="s-1"))["result"] == {"running": False}
    refused = await runtime.ask("browser_open", session="s-1")
    assert (refused["ok"], refused["error"]["code"]) == (False, "ENOENT")

    async with FakeBrowser() as fake:
        fake.write_port_file(sockets, "s-1")
        # Never on Windows: asking after the tool's process there sends Ctrl+C.
        assert (await runtime.ask("browser_answers", session="s-1"))["result"] == {"running": os.name == "posix"}
        # A session id that is a path names no browser, even where the files it leads to exist.
        aside = await runtime.ask("browser_answers", session=f"../{sockets.name}/s-1")
        assert aside["result"] == {"running": False}


@unix_only
@pytest.mark.asyncio
async def test_a_picture_is_passed_on_and_the_viewer_confirms_it(runtime, tool) -> None:
    stream = await runtime.watch()
    await tool.frame(1)
    assert (await runtime.said(stream))["seq"] == 1
    assert tool.sent("ack") == []      # the runtime confirms nothing it passed on

    sent = await runtime.ask("browser_send", target_req_id=stream, text='{"type": "ack", "seq": 1}')
    assert sent["result"] == {"ok": True}
    await _until(lambda: tool.sent("ack"))
    assert tool.sent("ack") == [{"type": "ack", "seq": 1}]


@unix_only
@pytest.mark.asyncio
async def test_a_command_answers_with_the_tools_data_or_its_words(runtime, tool) -> None:
    stream = await runtime.watch()
    tool.holds["url"] = asyncio.Event()
    slow = await runtime.send("browser_command", target_req_id=stream, action="url")
    # A command that waits for its page holds no other request.
    assert (await runtime.ask("browser_answers", session="s-1"))["result"] == {"running": True}
    tool.holds["url"].set()
    assert (await runtime.receive(slow))["result"] == {"data": {"url": "http://one.test/"}}

    tool.failures["navigate"] = "No such page"
    refused = await runtime.ask(
        "browser_command", target_req_id=stream, action="navigate", args={"url": "http://two.test/"},
    )
    assert refused["error"] == {"code": "EINTERNAL", "message": "No such page"}
    assert tool.commands[-1] == {"action": "navigate", "url": "http://two.test/"}


@unix_only
@pytest.mark.asyncio
async def test_each_watcher_has_a_stream_of_its_own(runtime, tool) -> None:
    first, second = await runtime.watch(), await runtime.watch()

    assert (await runtime.ask("browser_close", target_req_id=first))["result"] == {"ok": True}
    assert (await runtime.receive(first))["event"] == "closed"
    await _until(lambda: len(tool._sockets) == 1)
    await tool.frame(2)
    assert (await runtime.said(second))["seq"] == 2


@unix_only
@pytest.mark.asyncio
async def test_the_stream_says_closed_when_the_tool_goes(runtime, tool) -> None:
    stream = await runtime.watch()
    await tool.stop()
    assert (await runtime.receive(stream))["event"] == "closed"

    gone = await runtime.ask("browser_send", target_req_id=stream, text="{}")
    assert gone["error"]["code"] == "ENOENT"


@unix_only
@pytest.mark.asyncio
async def test_a_dropped_connection_leaves_no_task_and_no_open_socket(runtime, tool) -> None:
    stream = await runtime.watch()
    tool.holds["url"] = asyncio.Event()
    await runtime.send("browser_command", target_req_id=stream, action="url")
    await _until(lambda: tool.commands)
    assert len(_browser_tasks()) == 2

    await runtime.ws.close()
    await _until(lambda: not _browser_tasks() and not tool._sockets)


@unix_only
@pytest.mark.asyncio
async def test_what_is_too_large_is_left_out_and_the_connection_stays(runtime, tool, monkeypatch) -> None:
    monkeypatch.setattr(browser_op, "_PASS_LIMIT", 1000)
    stream = await runtime.watch()

    await tool.frame(7, "x" * 2000)
    assert (await runtime.said(stream))["type"] == "problem"
    # The tool sends no next picture before this one is confirmed, and the viewer never saw it.
    await _until(lambda: tool.sent("ack"))
    assert tool.sent("ack") == [{"type": "ack", "seq": 7}]
    await tool.frame(8)
    assert (await runtime.said(stream))["seq"] == 8

    tool.open_tab("t2", "x" * 2000)
    answer = await runtime.ask("browser_command", target_req_id=stream, action="tab_list")
    assert answer["error"]["code"] == "EINTERNAL"


@unix_only
@pytest.mark.asyncio
async def test_a_command_gets_its_sessions_browser_and_its_own_env_wins(runtime, sockets, monkeypatch) -> None:
    for name in ("AGENT_BROWSER_SESSION", "AGENT_BROWSER_STATE"):
        monkeypatch.delenv(name, raising=False)
    show = 'echo "$AGENT_BROWSER_SESSION $AGENT_BROWSER_STATE $AGENT_BROWSER_SOCKET_DIR"'
    state = runtime.root.resolve() / ".tmp" / "browser" / "sign-ins.json"
    asked = {"browser_session": "s-1", "browser_state": ".tmp/browser/sign-ins.json"}

    assert (await runtime.stdout(show, **asked)).split() == ["s-1", str(state), str(sockets)]
    assert state.read_text() == browser_files.EMPTY_STATE
    assert (await runtime.stdout(show, env={"AGENT_BROWSER_SESSION": "mine"}, **asked)).split()[0] == "mine"

    # A sign-in file outside the workspace costs the browser, never the command.
    outside = {"browser_session": "s-1", "browser_state": "../sign-ins.json"}
    assert (await runtime.stdout('echo "${AGENT_BROWSER_SESSION-none}"', **outside)).split() == ["none"]
    assert not (runtime.root.parent / "sign-ins.json").exists()
