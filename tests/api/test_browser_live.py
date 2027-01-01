"""The browser routes and the live view, against a stand-in for the browser, reached both ways: on this machine, and
through the runtime of a container (served in this process, on the host's own files).

``ada`` is an admin, ``bob`` holds full on the workspace, ``carol`` reads it, ``dave`` holds nothing on it.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from aiohttp.test_utils import TestServer
from fastapi import FastAPI
from pydantic import SecretStr
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from primer.api.config import AppConfig
from primer.api.errors import register_error_handlers
from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.api.routers import browser as browser_module
from primer.api.routers.terminal import terminal_router
from primer.bus.in_memory import InMemoryEventBus
from primer.model.access import Access
from primer.model.workspace import (
    ContainerConnectionSocket,
    ContainerReachabilityHostPort,
    ContainerWorkspaceConfig,
    LocalTemplateConfig,
    LocalWorkspaceConfig,
    Workspace,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.workspace.browser import EMPTY_STATE
from primer.workspace.browser_link import LocalBrowserLink
from primer.workspace.local.workspace import LocalWorkspace
from primer.workspace.runtime.runtime_client import RuntimeBrowserLink, RuntimeClient
from primer.workspace.runtime.ws_sandbox import WSSandbox
from primer.workspace.sandbox.tools import SandboxExec
from primer.workspace.sandbox.workspace import SandboxWorkspace
from tests._support.agent_browser import FakeBrowser
from tests._support.api_users import as_user
from tests.api.test_workspace_access_routes import _ActorMiddleware

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
SID = "s1"
LIVE = f"/v1/sessions/{SID}/browser/live"
ADA, BOB = as_user("ada", "admin"), as_user("bob")
ACCESS = Access(owners=["ada"], grants={"bob": "full", "carol": "read"})
ON_THIS_MACHINE, IN_A_CONTAINER = "this machine", "a container"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the browser is POSIX only")


class _Registry:
    def __init__(self) -> None:
        self.workspace: Any = None
        self.terminal_open = True

    async def attached(self, workspace_id: str) -> Any:
        return self.workspace

    async def get_workspace_row(self, workspace_id: str) -> Any:
        return SimpleNamespace(terminal_user_access=self.terminal_open)


class _Local(LocalWorkspace):
    """A local workspace with only what its browser methods read."""

    def __init__(self, root: Path, sockets: Path) -> None:
        self._real_root = root
        self._env = {"AGENT_BROWSER_SOCKET_DIR": str(sockets)}
        self._template = SimpleNamespace(tmp_path=".tmp", backend=SimpleNamespace(privileged=True))


async def _in_a_container(root: Path) -> tuple[SandboxWorkspace, RuntimeClient, TestServer]:
    from primer_runtime.server import build_app

    server = TestServer(build_app(token="made-up", workspace_root=str(root)))
    await server.start_server()
    client = RuntimeClient(url=str(server.make_url("/")).replace("http://", "ws://"), token="made-up")
    await client.connect()
    workspace = SandboxWorkspace(
        workspace_id="ws-1", template=SimpleNamespace(tmp_path=".tmp"),
        sandbox=WSSandbox(runtime_client=client, container_id="ws-1", workspace_root=str(root)),
        state_repo=None, truncation_store=None, tools=[], backend_kind="container", runtime_meta=None,
        workspace_root=str(root),
    )
    return workspace, client, server


class _World:
    """The app, a client on it, and a browser served on the app's own event loop."""

    def __init__(self, app: FastAPI, client: TestClient, root: Path) -> None:
        self.app, self.client, self.root = app, client, root
        self.browser = FakeBrowser()
        self.sign_ins = root / ".tmp" / "browser" / "sign-ins.json"
        self._frames = 0
        self.workspace: Any = None
        self.runtime: RuntimeClient | None = None
        self.link_class: type = LocalBrowserLink

    def call(self, func: Callable[..., Any], *args: Any) -> Any:
        return self.client.portal.call(func, *args)

    def rows(self, model: type) -> Any:
        return self.app.state.storage_provider.get_storage(model)

    def session(self, **fields: Any) -> None:
        row = self.call(self.rows(WorkspaceSession).get, SID)
        self.call(self.rows(WorkspaceSession).update, row.model_copy(update=fields))

    def watch(self, who: dict[str, str] = ADA) -> Any:
        return self.client.websocket_connect(LIVE, headers=who)

    def heard(self, ws: Any) -> None:
        """Send a picture and answer it: once its ack is back, everything sent before was read."""
        self._frames += 1
        self.call(self.browser.frame, self._frames)
        _until(ws, lambda message: message["type"] == "frame")
        ws.send_json({"type": "shown"})
        _eventually(lambda: any(ack["seq"] == self._frames for ack in self.browser.sent("ack")))

    def open_input(self, ws: Any) -> None:
        """Wait until typing arrives; the console is not told, so try until it does."""

        def arrived() -> bool:
            ws.send_json({"type": "text", "text": "a"})
            time.sleep(0.05)
            return bool(self.browser.sent("input_insert_text"))

        _eventually(arrived)
        self.heard(ws)


def _until(ws: Any, wanted: Callable[[dict[str, Any]], bool], *, seconds: float = 5) -> dict[str, Any]:
    """The next message ``wanted`` accepts; what comes before it is read and dropped."""
    deadline = time.monotonic() + seconds

    async def read() -> Any:
        with anyio.fail_after(deadline - time.monotonic()):      # the client's own read waits for ever
            return await ws._send_rx.receive()

    while True:
        try:
            message = ws.portal.call(read)
        except TimeoutError:
            raise AssertionError(f"not told within {seconds:g} seconds") from None
        ws._raise_on_close(message)
        said = json.loads(message["text"])
        if wanted(said):
            return said


def _state(ws: Any, **fields: Any) -> dict[str, Any]:
    return _until(ws, lambda m: m["type"] == "state" and all(m[key] == value for key, value in fields.items()))


def _status(world: _World, connected: bool) -> None:
    world.call(world.browser.push, {"type": "status", "connected": connected})


def _eventually(check: Callable[[], Any], *, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "never happened"
        time.sleep(0.02)


@pytest.fixture(params=[ON_THIS_MACHINE, IN_A_CONTAINER])
def world(request, fake_storage_provider, tmp_path, monkeypatch) -> Iterator[_World]:
    for interval in ("_LOOK_S", "_RECONNECT_S", "_TABS_S"):
        monkeypatch.setattr(browser_module, interval, 0.05)
    sockets = tmp_path / "sockets"
    monkeypatch.setenv("AGENT_BROWSER_SOCKET_DIR", str(sockets))      # the runtime reads its own environment
    (tmp_path / ".tmp" / "browser").mkdir(parents=True)

    app = FastAPI()
    register_error_handlers(app)
    app.state.storage_provider = fake_storage_provider
    app.state.provider_registry = object()      # only asked whether it is there
    app.state.config = AppConfig()
    app.state.event_bus = InMemoryEventBus()
    app.state.claim_engine = None
    app.state.workspace_registry = _Registry()
    app.add_middleware(_ActorMiddleware)
    app.include_router(browser_module.browser_router, prefix="/v1")
    app.include_router(terminal_router, prefix="/v1")

    with TestClient(app) as client:
        made = _World(app, client, tmp_path)
        server = None
        if request.param == IN_A_CONTAINER:
            made.workspace, made.runtime, server = made.call(_in_a_container, tmp_path)
            made.link_class = RuntimeBrowserLink
        else:
            made.workspace = _Local(tmp_path, sockets)
        app.state.workspace_registry.workspace = made.workspace
        made.call(made.rows(Workspace).create, Workspace(
            id="ws-1", template_id="t", provider_id="p", created_at=NOW, access=ACCESS,
            runtime_meta=WorkspaceRuntimeMeta(url="ws://ws-1", token=SecretStr("x")),
        ))
        made.call(made.rows(WorkspaceSession).create, WorkspaceSession(
            id=SID, workspace_id="ws-1", binding=AgentSessionBinding(agent_id="a1"), status=SessionStatus.PAUSED,
            created_at=NOW,
        ))
        made.call(made.browser.start)
        made.browser.write_port_file(sockets, SID)
        yield made
        if server is not None:
            made.call(made.runtime.aclose)
            made.call(server.close)
        made.call(made.browser.stop)


@pytest.mark.parametrize(
    ("url", "headers", "code", "reason"),
    [
        pytest.param(LIVE, {**ADA, "origin": "http://evil.test"}, 4403, "forbidden_origin", id="another page"),
        pytest.param(
            "/v1/workspaces/ws-1/terminal", {**ADA, "origin": "http://evil.test"}, 4403, "forbidden_origin",
            id="another page, the terminal",
        ),
        pytest.param(LIVE, {}, 4401, "auth_required", id="nobody"),
        pytest.param(LIVE, as_user("bob", "restricted"), 4403, "forbidden_role", id="a restricted user"),
        pytest.param(LIVE, as_user("carol"), 4403, "forbidden", id="a reader"),
        pytest.param(LIVE, as_user("dave"), 4404, "session_not_found", id="a stranger"),
        pytest.param("/v1/sessions/none/browser/live", ADA, 4404, "session_not_found", id="no such session"),
    ],
)
def test_the_live_view_is_refused(world, url, headers, code, reason):
    with pytest.raises(WebSocketDisconnect) as closed:
        with world.client.websocket_connect(url, headers=headers) as ws:
            ws.receive_json()

    assert (closed.value.code, closed.value.reason) == (code, reason)


def test_one_picture_waits_until_it_was_shown(world):
    with world.watch() as ws:
        assert _state(ws, running=True) == {"type": "state", "running": True, "control": "person", "may_control": True}
        world.call(world.browser.frame, 7)

        frame = _until(ws, lambda m: m["type"] == "frame")
        time.sleep(0.2)
        unconfirmed = world.browser.sent("ack")
        ws.send_json({"type": "shown"})

        assert frame == {"type": "frame", "data": "aGk=", "width": 1280, "height": 720}
        assert unconfirmed == []
        _eventually(lambda: world.browser.sent("ack") == [{"type": "ack", "seq": 7}])


def test_input_is_open_only_while_the_agent_cannot_move_the_page(world):
    world.session(status=SessionStatus.RUNNING)
    with world.watch() as ws:
        _state(ws, running=True, control="agent")
        ws.send_json({"type": "text", "text": "while it runs"})
        world.heard(ws)
        assert world.browser.sent("input_insert_text") == []

        answers = world.browser.holds["url"] = asyncio.Event()
        world.session(status=SessionStatus.PAUSED)
        _state(ws, control="person")
        _eventually(lambda: "url" in world.browser.actions())
        ws.send_json({"type": "text", "text": "before it answers"})
        world.heard(ws)
        assert world.browser.sent("input_insert_text") == []

        world.call(answers.set)
        world.open_input(ws)
        world.session(status=SessionStatus.RUNNING)
        _state(ws, control="agent")
        arrived = len(world.browser.sent("input_insert_text"))
        ws.send_json({"type": "text", "text": "after it started again"})
        world.heard(ws)
        assert len(world.browser.sent("input_insert_text")) == arrived


def test_what_the_person_does_reaches_the_browser(world):
    with world.watch() as ws:
        world.open_input(ws)
        before = len(world.browser.received)
        ws.send_json({"type": "mouse", "kind": "down", "x": 1, "y": 2, "button": "left", "clicks": 1})
        ws.send_json({"type": "mouse", "kind": "move", "x": 5, "y": 2, "button": "left"})
        ws.send_json({"type": "key", "kind": "down", "key": "b", "code": "KeyB", "text": "b", "key_code": 66})
        ws.send_json({"type": "select_all"})
        ws.send_json({"type": "nothing we know"})
        ws.send_json({"type": "copy"})

        copied = _until(ws, lambda m: m["type"] == "copied")

        assert copied == {"type": "copied", "text": "the selected words"}
        press, drag, key, all_down, all_up, copy = world.browser.received[before:]
        assert (press["eventType"], press["clickCount"], "buttons" in press) == ("mousePressed", 1, False)
        assert (drag["eventType"], drag["buttons"]) == ("mouseMoved", 1)
        assert (key["eventType"], key["text"], key["windowsVirtualKeyCode"]) == ("keyDown", "b", 66)
        assert (all_down["commands"], all_up["eventType"]) == (["selectAll"], "keyUp")
        assert copy == {"type": "input_read_clipboard"}


def test_the_clipboard_is_passed_on_once_for_each_copy_asked_for(world):
    def unasked(ws):
        world.call(world.browser.push, {"type": "clipboard", "text": "nobody asked"})
        world.call(world.browser.frame, 1000)      # sent after it: whatever was passed on arrives before this
        told: list[str] = []
        _until(ws, lambda m: told.append(m["type"]) or m["type"] == "frame")
        assert "copied" not in told

    with world.watch() as ws:
        world.open_input(ws)
        unasked(ws)
        ws.send_json({"type": "copy"})
        assert _until(ws, lambda m: m["type"] == "copied")["text"] == "the selected words"
        unasked(ws)


@pytest.mark.parametrize(
    ("said", "command"),
    [
        ({"type": "go", "url": "https://two.test/"}, {"action": "navigate", "url": "https://two.test/"}),
        ({"type": "back"}, {"action": "back"}),
        ({"type": "reload"}, {"action": "reload"}),
        ({"type": "tab", "id": "t1"}, {"action": "tab_switch", "tabId": "t1"}),
        ({"type": "close_tab", "id": "t1"}, {"action": "tab_close", "tabId": "t1"}),
    ],
)
def test_a_button_of_the_browser_is_a_command(world, said, command):
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json(said)

        _eventually(lambda: command in world.browser.commands)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "javascript:alert(1)", "two.test",
    "http://[", "http://\u2100.test/",      # neither can be taken apart
])
def test_only_web_addresses_are_opened(world, url):
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json({"type": "go", "url": url})

        told = _until(ws, lambda m: m["type"] == "problem")

        assert told["message"] == "Only http and https addresses can be opened."
        assert "navigate" not in world.browser.actions()


def test_a_command_that_fails_says_why(world):
    world.browser.failures["reload"] = "the page is gone"
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json({"type": "reload"})

        assert _until(ws, lambda m: m["type"] == "problem")["message"] == "the page is gone"


def test_a_tab_is_brought_forward_only_after_a_press(world):
    def listed(tab_id: str) -> Callable[[dict[str, Any]], bool]:
        return lambda m: m["type"] == "tabs" and tab_id in [tab["id"] for tab in m["tabs"]]

    with world.watch() as ws:
        world.open_input(ws)
        world.browser.open_tab("t2", "http://two.test/")
        _until(ws, listed("t2"))
        assert "tab_switch" not in world.browser.actions()

        ws.send_json({"type": "mouse", "kind": "down", "x": 1, "y": 1, "button": "left", "clicks": 1})
        world.heard(ws)
        world.browser.open_tab("t3", "http://three.test/")

        _eventually(lambda: {"action": "tab_switch", "tabId": "t3"} in world.browser.commands)


def test_a_browser_that_ends_and_comes_back(world):
    with world.watch() as ws:
        _state(ws, running=True)
        world.call(world.browser.stop)
        _state(ws, running=False)
        world.call(world.browser.start)

        _state(ws, running=True)


def test_nothing_is_asked_of_a_browser_that_is_not_there(world):
    """Most of the tool's commands start a browser where none runs; asking after a crash would open an empty one."""
    world.browser.connected = False
    with world.watch() as ws:
        _state(ws, running=False)
        time.sleep(0.3)
        assert world.browser.commands == []

        _status(world, True)
        world.open_input(ws)
        _status(world, False)
        _state(ws, running=False)
        time.sleep(0.2)      # what was asked for already arrives
        asked = len(world.browser.commands)
        world.session(status=SessionStatus.RUNNING)      # something was typed, and is not saved from nothing
        _state(ws, control="agent")
        time.sleep(0.3)

        assert len(world.browser.commands) == asked


def test_who_has_the_browser_is_read_after_the_connection_is_made(world, monkeypatch):
    opening, opened = asyncio.Event(), asyncio.Event()
    real = world.workspace.open_browser

    async def slow(session_id: str) -> Any:
        opening.set()
        await opened.wait()
        return await real(session_id)

    monkeypatch.setattr(world.workspace, "open_browser", slow)
    with world.watch() as ws:
        _eventually(opening.is_set)
        world.session(status=SessionStatus.RUNNING)      # the agent goes on while the connection is being made
        world.call(opened.set)

        assert _until(ws, lambda m: m["type"] == "state" and m["running"])["control"] == "agent"


def test_access_taken_away_closes_the_view(world):
    with pytest.raises(WebSocketDisconnect) as closed:
        with world.watch(BOB) as ws:
            _state(ws, running=True)
            row = world.call(world.rows(Workspace).get, "ws-1")
            less = Access(owners=["ada"], grants={"bob": "read"}, rev=ACCESS.rev + 1)
            world.call(world.rows(Workspace).update, row.model_copy(update={"access": less}))
            _until(ws, lambda _message: False)

    assert closed.value.code == 4403


def test_a_terminal_closed_to_users_stops_input_and_not_the_picture(world):
    with world.watch(BOB) as ws:
        world.open_input(ws)
        world.app.state.workspace_registry.terminal_open = False
        _state(ws, may_control=False)
        arrived = len(world.browser.sent("input_insert_text"))
        ws.send_json({"type": "text", "text": "no more"})

        world.heard(ws)      # a picture still comes, and is confirmed

        assert len(world.browser.sent("input_insert_text")) == arrived


@pytest.mark.parametrize("end", ["handed back", "connection closed"])
@pytest.mark.parametrize("typed", [True, False])
def test_sign_ins_are_saved_when_the_browser_leaves_the_person(world, end, typed):
    with world.watch() as ws:
        if typed:
            world.open_input(ws)
        else:
            _state(ws, control="person")
            _eventually(lambda: "url" in world.browser.actions())
        if end == "handed back":
            world.session(status=SessionStatus.RUNNING)
            _state(ws, control="agent")

    if typed:
        _eventually(lambda: world.sign_ins.exists() and world.sign_ins.stat().st_mode & 0o777 == 0o600)
        saved = [command for command in world.browser.commands if command["action"] == "state_save"]
        assert saved == [{"action": "state_save", "path": str(world.sign_ins)}]
    else:
        time.sleep(0.2)
        assert "state_save" not in world.browser.actions()


@pytest.mark.parametrize(("close", "told"), [("lost", []), ("refused", ["not now"])])
def test_the_sign_ins_are_cleared_whatever_close_answers(world, close, told):
    """The tool ends as it answers a close, so the answer can be lost. A problem is told only if it did not end."""
    world.sign_ins.write_text('{"cookies": [{"name": "who"}]}')
    if close == "lost":
        world.browser.lost_answers.add("close")
    else:
        world.browser.failures["close"] = "not now"
    seen: list[dict[str, Any]] = []
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json({"type": "clear_sign_ins"})
        _eventually(lambda: world.sign_ins.read_text() == EMPTY_STATE)
        time.sleep(0.3)      # a problem would have been told by now
        world.session(status=SessionStatus.RUNNING)
        _until(ws, lambda m: seen.append(m) or (m["type"] == "state" and m["control"] == "agent"))
        assert [m["message"] for m in seen if m["type"] == "problem"] == told
        assert world.sign_ins.read_text() == EMPTY_STATE

        if close == "refused":      # the browser is still there, so the person gets it back
            world.session(status=SessionStatus.PAUSED)
            world.browser.received.clear()
            world.open_input(ws)


def test_clearing_the_sign_ins_closes_the_browser_and_empties_the_file(world):
    world.sign_ins.write_text('{"cookies": [{"name": "who"}]}')
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json({"type": "clear_sign_ins"})

        _state(ws, running=False)

        _eventually(lambda: world.sign_ins.read_text() == EMPTY_STATE)
        world.session(status=SessionStatus.RUNNING)
        _state(ws, control="agent")

    assert "close" in world.browser.actions()
    assert "state_save" not in world.browser.actions()
    assert world.sign_ins.read_text() == EMPTY_STATE


def test_the_sign_ins_are_cleared_at_once_while_commands_wait(world):
    slow = world.browser.holds["reload"] = asyncio.Event()
    closed = world.browser.holds["close"] = asyncio.Event()
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json({"type": "reload"})
        _eventually(lambda: "reload" in world.browser.actions())
        ws.send_json({"type": "back"})      # waits behind the one that runs

        ws.send_json({"type": "clear_sign_ins"})

        _eventually(lambda: "close" in world.browser.actions())
        world.call(slow.set)
        time.sleep(0.2)
        assert "back" not in world.browser.actions()      # it was for the browser that is closing
        world.call(closed.set)


@pytest.mark.parametrize("end", ["handed back", "connection closed"])
def test_clearing_goes_on_when_the_browser_leaves_the_person(world, end):
    """And nothing follows the close, neither a press nor a look at the tabs: it would start a browser again."""
    world.sign_ins.write_text('{"cookies": [{"name": "who"}]}')
    closed = world.browser.holds["close"] = asyncio.Event()
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json({"type": "clear_sign_ins"})
        _eventually(lambda: "close" in world.browser.actions())
        ws.send_json({"type": "go", "url": "http://two.test/"})
        ws.send_json({"type": "text", "text": "too late"})
        world.heard(ws)
        sent = world.browser.actions()
        if end == "handed back":
            world.session(status=SessionStatus.RUNNING)
            _state(ws, control="agent")
    world.call(closed.set)

    _eventually(lambda: world.sign_ins.read_text() == EMPTY_STATE)
    time.sleep(0.2)
    assert world.browser.actions() == sent and not {"navigate", "state_save"} & set(sent)
    assert "too late" not in [message["text"] for message in world.browser.sent("input_insert_text")]
    assert world.sign_ins.read_text() == EMPTY_STATE


@pytest.mark.parametrize(("lost", "code"), [("access", 4403), ("session", 4404)])
def test_input_stops_before_a_close_that_waits(world, monkeypatch, lost, code):
    closing, release = asyncio.Event(), asyncio.Event()
    real = WebSocket.close

    async def slow(socket: WebSocket, code: int = 1000, reason: str | None = None) -> None:
        closing.set()
        await release.wait()
        await real(socket, code, reason)

    monkeypatch.setattr(WebSocket, "close", slow)
    with pytest.raises(WebSocketDisconnect) as closed:
        with world.watch(BOB) as ws:
            world.open_input(ws)
            if lost == "session":
                world.call(world.rows(WorkspaceSession).delete, SID)
            else:
                row = world.call(world.rows(Workspace).get, "ws-1")
                less = Access(owners=["ada"], grants={"bob": "read"}, rev=ACCESS.rev + 1)
                world.call(world.rows(Workspace).update, row.model_copy(update={"access": less}))
            _eventually(closing.is_set)
            typed, acks = len(world.browser.sent("input_insert_text")), len(world.browser.sent("ack"))
            ws.send_json({"type": "text", "text": "too late"})
            ws.send_json({"type": "clear_sign_ins"})
            ws.send_json({"type": "shown"})
            _eventually(lambda: len(world.browser.sent("ack")) > acks)      # what came before it was read
            time.sleep(0.2)      # a close would have arrived by now

            assert len(world.browser.sent("input_insert_text")) == typed
            assert "close" not in world.browser.actions()
            world.call(release.set)
            _until(ws, lambda _message: False)

    assert closed.value.code == code


def test_the_browser_can_end_between_two_keys(world, monkeypatch):
    """Select all is two messages."""
    real, ended = world.link_class.send, []

    async def send(link: Any, message: dict[str, Any]) -> None:
        await real(link, message)
        if message["type"] == "input_keyboard" and not ended:
            ended.append(True)
            await world.browser.stop()
            await asyncio.sleep(0.2)      # the view hears the end before the second message

    monkeypatch.setattr(world.link_class, "send", send)
    with world.watch() as ws:
        world.open_input(ws)
        ws.send_json({"type": "select_all"})
        _state(ws, running=False)
        world.call(world.browser.start)

        _state(ws, running=True)      # the view lives on


def test_the_tabs_are_told_again_after_the_browser_was_gone(world):
    with world.watch() as ws:
        first = _until(ws, lambda m: m["type"] == "tabs")
        _status(world, False)
        _state(ws, running=False)
        _status(world, True)

        assert _until(ws, lambda m: m["type"] == "tabs") == first


@pytest.mark.parametrize("world", [IN_A_CONTAINER], indirect=True)
def test_a_watch_outlasts_a_lost_connection_to_the_runtime(world):
    with world.watch() as ws:
        _state(ws, running=True)
        world.call(world.runtime._ws.close)
        _state(ws, running=False)

        _state(ws, running=True)      # a new link, once the connection is back


def _sandbox_the_commands(world: _World) -> None:
    world.workspace.template.backend.privileged = False


def _speak_1_8(world: _World) -> None:
    world.runtime._negotiated_version = "1.8"


@pytest.mark.parametrize(
    ("world", "change"),
    [
        pytest.param(ON_THIS_MACHINE, _sandbox_the_commands, id="sandboxed commands"),
        pytest.param(IN_A_CONTAINER, _speak_1_8, id="a runtime before 1.9"),
    ],
    indirect=["world"],
)
def test_a_workspace_that_can_show_no_browser(world, change):
    change(world)

    answered = world.client.get(f"/v1/sessions/{SID}/browser", headers=ADA)
    with world.watch() as ws:
        _state(ws, running=False)
        time.sleep(0.2)      # a few looks for a browser

    assert answered.json() == {"running": False, "may_control": True}
    assert world.browser.commands == [] and world.browser.received == []


@pytest.mark.parametrize(("protocol", "told"), [("1.9", True), ("1.8", False)])
@pytest.mark.parametrize("world", [IN_A_CONTAINER], indirect=True)
def test_a_command_in_a_container_gets_its_sessions_browser(world, protocol, told):
    world.runtime._negotiated_version = protocol
    tool = SandboxExec(world.workspace.sandbox, workspace_root=str(world.root), browser_state=str(world.sign_ins))
    args = tool.parameters()(command='echo "$AGENT_BROWSER_SESSION $AGENT_BROWSER_STATE"', description="d")

    done = world.call(tool.execute, args, SimpleNamespace(session_id=SID, abort=None))

    assert (f"{SID} {world.sign_ins}" in done.output) is told


class _Backend:
    def __init__(self, handle: Any) -> None:
        self.handle, self.attaches = handle, 0

    async def initialize(self) -> None:
        pass

    def held(self, workspace_id: str) -> Any:
        return self.handle

    async def get(self, workspace_id: str, *, template: Any = None) -> Any:
        self.attaches += 1
        return self.handle


_CONTAINER = (WorkspaceProviderType.CONTAINER, ContainerWorkspaceConfig(
    runtime="docker", connection=ContainerConnectionSocket(socket_path="/nowhere.sock"),
    reachability=ContainerReachabilityHostPort(),
))
_LOCAL = (WorkspaceProviderType.LOCAL, LocalWorkspaceConfig(root_path="/nowhere"))
_STOPPED, _RUNNING = SimpleNamespace(connected=False), SimpleNamespace(connected=True)


@pytest.mark.parametrize(
    ("kind", "privileged", "built", "handle", "given", "attaches"),
    [
        pytest.param(_CONTAINER, None, False, _RUNNING, False, 0, id="no backend yet"),
        pytest.param(_CONTAINER, None, True, None, False, 0, id="not held"),
        pytest.param(_CONTAINER, None, True, _STOPPED, False, 0, id="its container is stopped"),
        pytest.param(_CONTAINER, None, True, _RUNNING, True, 0, id="held and connected"),
        pytest.param(_LOCAL, True, False, _RUNNING, True, 1, id="a local one is attached"),
        pytest.param(_LOCAL, False, False, _RUNNING, False, 0, id="a sandboxed local one is never asked for"),
    ],
)
async def test_a_look_starts_nothing(fake_storage_provider, kind, privileged, built, handle, given, attaches):
    backend = _Backend(handle)
    await fake_storage_provider.get_storage(WorkspaceProvider).create(
        WorkspaceProvider(id="p", provider=kind[0], config=kind[1]),
    )
    snapshot = None if privileged is None else WorkspaceTemplate(
        description="t", provider_id="p", backend=LocalTemplateConfig(privileged=privileged),
    )
    await fake_storage_provider.get_storage(Workspace).create(Workspace(
        id="ws-1", template_id="t", provider_id="p", created_at=NOW, access=ACCESS, template_snapshot=snapshot,
        runtime_meta=WorkspaceRuntimeMeta(url="ws://ws-1", token=SecretStr("x")),
    ))
    registry = WorkspaceRegistry(fake_storage_provider, factory=lambda _row: backend)
    if built:
        await registry.get_backend("p")

    assert await registry.attached("ws-1") is (handle if given else None)
    assert backend.attaches == attaches


@pytest.mark.parametrize(
    ("who", "terminal_open", "port_file", "answer"),
    [
        pytest.param(ADA, False, True, {"running": True, "may_control": True}, id="an admin"),
        pytest.param(BOB, True, True, {"running": True, "may_control": True}, id="the terminal is open to users"),
        pytest.param(BOB, False, True, {"running": True, "may_control": False}, id="the terminal is closed to users"),
        pytest.param(ADA, False, False, {"running": False, "may_control": True}, id="no browser"),
    ],
)
def test_whether_a_browser_is_open(world, who, terminal_open, port_file, answer):
    world.app.state.workspace_registry.terminal_open = terminal_open
    if not port_file:
        (world.root / "sockets" / f"{SID}.stream").unlink()

    answered = world.client.get(f"/v1/sessions/{SID}/browser", headers=who)

    assert (answered.status_code, answered.json()) == (200, answer)


@pytest.mark.parametrize(
    ("who", "status", "code", "events"),
    [
        pytest.param(ADA, SessionStatus.RUNNING, 204, 1, id="an admin, while a turn runs"),
        pytest.param(BOB, SessionStatus.RUNNING, 403, 0, id="the terminal is closed to users"),
        pytest.param(as_user("carol"), SessionStatus.RUNNING, 403, 0, id="a reader"),
        pytest.param(ADA, SessionStatus.ENDED, 409, 0, id="the agent has finished"),
    ],
)
def test_take_control(world, who, status, code, events):
    world.app.state.workspace_registry.terminal_open = False
    world.session(status=status)

    answered = world.client.post(f"/v1/sessions/{SID}/browser/take_control", headers=who)

    assert answered.status_code == code, answered.text
    assert world.call(world.rows(WorkspaceSession).get, SID).pause_requested is (code == 204)
    store = world.app.state.storage_provider.get_event_store()
    logged = [e for e in world.call(store.read_after, 0) if e.event_type == "session.browser_taken"]
    assert len(logged) == events
    assert all((e.session_id, e.workspace_id, e.actor) == (SID, "ws-1", "user:ada") for e in logged)
