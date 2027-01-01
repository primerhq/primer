"""A stand-in for the live server `agent-browser` runs on 127.0.0.1: the picture WebSocket and the command address."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from aiohttp import web

_EMPTY_PAGE = {"cookies": [{"name": "who", "value": "me"}], "origins": []}


def _tab(tab_id: str, url: str, *, active: bool = False) -> dict[str, Any]:
    return {"tabId": tab_id, "title": url, "url": url, "active": active, "type": "page"}


class FakeBrowser:
    """``received`` holds what came over the WebSocket, ``commands`` the command bodies. An ``Event`` in ``holds``
    delays that command until it is set, a text in ``failures`` makes it fail with those words, and a command in
    ``lost_answers`` is done but never answered. ``connected`` is what a new viewer is told about the browser.
    """

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []
        self.holds: dict[str, asyncio.Event] = {}
        self.failures: dict[str, str] = {}
        self.lost_answers: set[str] = set()
        self.connected = True
        self.tabs = [_tab("t1", "http://one.test/", active=True)]
        self.selection = "the selected words"
        self.port = 0
        self._sockets: set[web.WebSocketResponse] = set()
        self._runner: web.AppRunner | None = None
        self._files: list[Path] = []
        self._dropping: asyncio.Task[None] | None = None

    async def start(self) -> None:
        app = web.Application()
        app.add_routes([
            web.get("/", self._live), web.get("/api/status", self._status), web.post("/api/command", self._command),
        ])
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", self.port).start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        """As a killed tool ends: its connections close, then nothing listens. The port file stays."""
        for hold in self.holds.values():
            hold.set()
        await self._drop()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def __aenter__(self) -> FakeBrowser:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    def write_port_file(self, folder: Path, session_id: str) -> None:
        """The two files the tool keeps by its socket: the port it serves on, and the process that does."""
        folder.mkdir(parents=True, exist_ok=True)
        for kind, number in (("stream", self.port), ("pid", os.getpid())):
            path = folder / f"{session_id}.{kind}"
            path.write_text(str(number))
            self._files.append(path)

    def open_tab(self, tab_id: str, url: str) -> None:
        """A page a click opens stays behind the one in front."""
        self.tabs = [*self.tabs, _tab(tab_id, url)]

    def sent(self, kind: str) -> list[dict[str, Any]]:
        return [message for message in self.received if message.get("type") == kind]

    def actions(self) -> list[str]:
        return [command["action"] for command in self.commands]

    async def push(self, message: dict[str, Any]) -> None:
        for socket in list(self._sockets):
            await socket.send_json(message)

    async def frame(self, seq: int, data: str = "aGk=", *, width: int = 1280, height: int = 720) -> None:
        await self.push({"type": "frame", "seq": seq, "data": data, "metadata": {"deviceWidth": width, "deviceHeight": height}})

    async def _live(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, timeout=1)
        await socket.prepare(request)
        self._sockets.add(socket)
        try:
            await socket.send_json({"type": "status", "connected": self.connected})
            async for message in socket:
                data = json.loads(message.data)
                self.received.append(data)
                if data.get("type") == "input_read_clipboard":
                    await socket.send_json({"type": "clipboard", "text": self.selection})
        finally:
            self._sockets.discard(socket)
        return socket

    async def _status(self, _request: web.Request) -> web.Response:
        return web.json_response({"engine": "chrome"})

    async def _command(self, request: web.Request) -> web.Response:
        # The real server takes commands from its own origin only.
        if request.headers.get("Origin") != f"http://127.0.0.1:{self.port}":
            return web.json_response({"success": False, "error": "Forbidden origin"}, status=403)
        body = await request.json()
        self.commands.append(body)
        action = body["action"]
        if action in self.holds:
            await self.holds[action].wait()
        if action in self.failures:
            return web.json_response({"success": False, "error": self.failures[action]})
        data = await self._run(action, body)
        if action in self.lost_answers and request.transport is not None:
            if self._dropping is not None:
                await self._dropping      # the viewers are gone before the answer is lost
            request.transport.close()
        return web.json_response({"success": True, "data": data})

    async def _run(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        active = next((tab for tab in self.tabs if tab["active"]), self.tabs[0])
        if action == "url":
            return {"url": active["url"]}
        if action == "navigate":
            self.tabs = [tab if tab is not active else {**tab, "url": body["url"]} for tab in self.tabs]
        elif action == "tab_list":
            return {"tabs": self.tabs}
        elif action == "tab_switch":
            self.tabs = [{**tab, "active": tab["tabId"] == body["tabId"]} for tab in self.tabs]
        elif action == "tab_close":
            self.tabs = [tab for tab in self.tabs if tab["tabId"] != body["tabId"]]
        elif action == "state_save":
            Path(body["path"]).write_text(json.dumps(_EMPTY_PAGE))
            return {"saved": True}
        elif action == "close":
            for path in self._files:
                path.unlink(missing_ok=True)
            # In the background: the answer goes out first, then the connections close, as the tool does it.
            self._dropping = asyncio.create_task(self._drop())
        return {}

    async def _drop(self) -> None:
        for socket in list(self._sockets):
            await socket.close()
