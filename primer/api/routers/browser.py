"""A session's browser for the console: whether one is open, taking it over, and the live view of it.

Watching needs FULL on the session. Driving it needs the terminal's rule as well, and works only while the agent cannot
move the page (:func:`~primer.session.browser_control.browser_control`). Nothing seen or typed here is kept or logged.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from contextlib import suppress
from time import monotonic
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Path, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from primer.access.person import person_from_request
from primer.access.workspaces import WorkspaceAccessWatch, require_session
from primer.api.deps import get_claim_engine, get_event_bus, get_storage_provider, require_auth_ws, require_user_ws
from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.api.routers.terminal import terminal_allowed
from primer.api.ws_origin import same_origin
from primer.events.recorder import actor_of, recorder_for
from primer.int.workspace import Workspace
from primer.model.access import AccessLevel
from primer.model.except_ import AccessDeniedError, NotFoundError, PrimerError
from primer.model.tool_call_task import ToolCallTask
from primer.model.workspace_session import WorkspaceSession
from primer.session.browser_control import BrowserControl, browser_control, take_control
from primer.workspace.browser_link import BrowserCommandError, BrowserLink
from primer.workspace.session_factory import SessionInterruptDeps

logger = logging.getLogger(__name__)

browser_router = APIRouter(tags=["sessions"])

_LOOK_S = 1.0          # access, the session and who has the browser are read this often
_RECONNECT_S = 2.0
_TABS_S = 2.0
_NEW_TAB_S = 3.0       # a tab that opens this soon after a press is the person's own
_URL_S = 20
_TAB_LIST_S = 10
_SAVE_S = 10

#: Kept until done: the last save outlives the connection that asked for it.
_PUTTING_AWAY: set[asyncio.Task[None]] = set()


class SessionBrowserResponse(BaseModel):
    running: bool
    may_control: bool


# ---------------------------------------------------------------------------
# What the console may say
# ---------------------------------------------------------------------------


class _Plain(BaseModel):
    type: Literal["shown", "select_all", "copy", "back", "reload", "clear_sign_ins"]


class _Mouse(BaseModel):
    type: Literal["mouse"]
    kind: Literal["move", "down", "up", "wheel"]
    x: float
    y: float
    button: Literal["none", "left", "middle", "right", "back", "forward"] = "none"
    clicks: int = Field(0, ge=0, le=3)
    dx: float = 0
    dy: float = 0
    modifiers: int = Field(0, ge=0, le=15)


class _Key(BaseModel):
    type: Literal["key"]
    kind: Literal["down", "up"]
    key: str = Field(max_length=64)
    code: str = Field(max_length=64)
    text: str = Field("", max_length=16)
    modifiers: int = Field(0, ge=0, le=15)
    key_code: int = Field(0, ge=0, le=255)


class _Text(BaseModel):
    type: Literal["text"]
    text: str = Field(max_length=100_000)


class _Go(BaseModel):
    type: Literal["go"]
    url: str = Field(max_length=8_000)


class _Tab(BaseModel):
    type: Literal["tab", "close_tab"]
    id: str = Field(max_length=200)


_FROM_CONSOLE: TypeAdapter = TypeAdapter(
    Annotated[_Plain | _Mouse | _Key | _Text | _Go | _Tab, Field(discriminator="type")]
)

_MOUSE_EVENTS = {"move": "mouseMoved", "down": "mousePressed", "up": "mouseReleased", "wheel": "mouseWheel"}
_HELD_BUTTONS = {"left": 1, "right": 2, "middle": 4}


def _for_browser(said: _Mouse | _Key | _Text | _Plain) -> list[dict[str, Any]]:
    """The messages the browser takes for one thing the person did."""
    if isinstance(said, _Mouse):
        message = {
            "type": "input_mouse", "eventType": _MOUSE_EVENTS[said.kind], "x": said.x, "y": said.y,
            "button": said.button, "clickCount": said.clicks, "deltaX": said.dx, "deltaY": said.dy,
            "modifiers": said.modifiers,
        }
        # The browser works out what is held for a press and a release only; without this a drag selects nothing.
        if said.kind == "move" and said.button != "none":
            message["buttons"] = _HELD_BUTTONS.get(said.button, 0)
        return [message]
    if isinstance(said, _Key):
        return [{
            "type": "input_keyboard", "eventType": "keyDown" if said.kind == "down" else "keyUp", "key": said.key,
            "code": said.code, "text": said.text if said.kind == "down" else "", "modifiers": said.modifiers,
            "windowsVirtualKeyCode": said.key_code,
        }]
    if isinstance(said, _Text):
        return [{"type": "input_insert_text", "text": said.text}]
    if said.type == "copy":
        return [{"type": "input_read_clipboard"}]
    key = {"type": "input_keyboard", "key": "a", "code": "KeyA", "modifiers": 2}
    return [{**key, "eventType": "keyDown", "commands": ["selectAll"]}, {**key, "eventType": "keyUp"}]


def _is_web(url: str) -> bool:
    try:
        return urlsplit(url).scheme in ("http", "https")
    except ValueError:      # ``http://[``, or a host that changes when normalised; the words name the address
        return False


def _command_for(said: _Go | _Tab | _Plain) -> tuple[str, dict[str, Any]]:
    if isinstance(said, _Go):
        return "navigate", {"url": said.url}
    if isinstance(said, _Tab):
        return ("tab_switch" if said.type == "tab" else "tab_close"), {"tabId": said.id}
    return said.type, {}


async def _workspace(app: Any, row: WorkspaceSession) -> Workspace | None:
    """The workspace to look for the browser in. A look starts nothing, so a stopped container is none."""
    try:
        return await app.state.workspace_registry.attached(row.workspace_id)
    except PrimerError:
        logger.debug("no workspace to look for the browser of session %s in", row.id, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# The live view
# ---------------------------------------------------------------------------


class _LiveView:
    """One console watching one session's browser: what it is told, and what it may pass on."""

    def __init__(self, websocket: WebSocket, row: WorkspaceSession) -> None:
        storage = websocket.app.state.storage_provider
        self._websocket = websocket
        self._row = row
        self._sessions = storage.get_storage(WorkspaceSession)
        self._jobs = storage.get_storage(ToolCallTask)
        self._access = WorkspaceAccessWatch(storage, person_from_request(websocket), row.workspace_id, AccessLevel.FULL)
        self._sending = asyncio.Lock()
        self._commands: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=1)
        self._workspace: Workspace | None = None
        self._link: BrowserLink | None = None
        # The tool's word for whether a browser runs, None until it says. Most commands start one where none does,
        # so nothing but ``close`` is sent until it says one runs.
        self._connected: bool | None = None
        self._control: BrowserControl | None = None
        self._may_control = False
        self._input_open = False
        self._touched = False              # something the person did may have changed the sign-ins
        self._clearing = False             # the browser is closing: whatever follows ``close`` would start one again
        self._pressed_at = float("-inf")
        self._copies_asked = 0             # answers to "copy" still due: any other "clipboard" message is dropped
        self._frame_seq: int | None = None
        self._known_tabs: set[str] | None = None
        self._told_state: dict[str, Any] | None = None
        self._told_tabs: list[dict[str, Any]] | None = None
        self._next_connect = self._next_tabs = 0.0
        self._reader: asyncio.Task[None] | None = None
        self._probe: asyncio.Task[None] | None = None
        self._listing: asyncio.Task[None] | None = None
        self._saves: set[asyncio.Task[None]] = set()

    async def run(self) -> None:
        tasks = [
            asyncio.create_task(self._hear_console()),
            asyncio.create_task(self._watch()),
            asyncio.create_task(self._run_commands()),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            ending = [*tasks, self._reader, self._probe, self._listing]
            for task in ending:
                if task is not None:
                    task.cancel()
            last = asyncio.create_task(self._put_away([task for task in ending if task is not None]))
            _PUTTING_AWAY.add(last)
            last.add_done_callback(_PUTTING_AWAY.discard)
            await asyncio.shield(last)

    async def _put_away(self, ending: list[asyncio.Task[None]]) -> None:
        await asyncio.gather(*ending, return_exceptions=True)
        self._save_sign_ins()
        await asyncio.gather(*self._saves, return_exceptions=True)
        if self._link is not None:
            await self._link.close()

    # -- to the console ------------------------------------------------------

    async def _tell(self, message: dict[str, Any]) -> None:
        async with self._sending:
            with suppress(WebSocketDisconnect, RuntimeError):     # gone: hearing it ends the view
                await self._websocket.send_json(message)

    async def _problem(self, words: str) -> None:
        await self._tell({"type": "problem", "message": words})

    async def _tell_state(self) -> None:
        # Its first word follows the connection at once; "no browser" before that would only blink.
        if self._control is None or (self._link is not None and self._connected is None):
            return
        state = {
            "type": "state", "running": self._link is not None and self._connected is True,
            "control": self._control.value, "may_control": self._may_control,
        }
        if state != self._told_state:
            self._told_state = state
            await self._tell(state)

    async def _close(self, code: int, reason: str) -> None:
        # Input goes first: the close can wait for a viewer that reads slowly.
        self._may_control = False
        self._shut_input()
        async with self._sending:
            with suppress(WebSocketDisconnect, RuntimeError):
                await self._websocket.close(code=code, reason=reason)

    # -- the look each second ------------------------------------------------

    async def _watch(self) -> None:
        while await self._look():
            await asyncio.sleep(_LOOK_S)

    async def _look(self) -> bool:
        """False once the view is closed: access went, or the session did."""
        try:
            await self._access.check()
            # Before the row is read: connecting takes a while, and who has the browser must not be older than that.
            if self._link is None and monotonic() >= self._next_connect:
                await self._connect()
            row = await self._sessions.get(self._row.id)
            if row is None:
                await self._close(4404, "session_not_found")
                return False
            may_control = await terminal_allowed(self._websocket, row.workspace_id)
            control = await browser_control(row, self._jobs)
        except NotFoundError:
            await self._close(4404, "session_not_found")
            return False
        except AccessDeniedError:
            await self._close(4403, "forbidden")
            return False
        self._row = row
        self._apply(control, may_control)
        await self._tell_state()
        self._poll_tabs()
        return True

    def _apply(self, control: BrowserControl, may_control: bool) -> None:
        """Open or close the person's input; what they did is saved as the browser leaves their hands."""
        was, self._control, self._may_control = self._control, control, may_control
        if control is not BrowserControl.PERSON or not may_control:
            self._shut_input()
            if was is BrowserControl.PERSON and control is not BrowserControl.PERSON:
                self._save_sign_ins()
        elif self._link is not None and self._connected and not self._input_open and not self._clearing:
            if self._probe is None or self._probe.done():
                self._probe = asyncio.create_task(self._open_input(self._link))

    def _shut_input(self) -> None:
        self._input_open = False
        self._copies_asked = 0
        if self._probe is not None:
            self._probe.cancel()

    async def _open_input(self, link: BrowserLink) -> None:
        """Input opens once the browser answers: until then the last command of the agent may still be running."""
        try:
            await link.command("url", timeout=_URL_S)
        except BrowserCommandError as exc:
            await self._problem(str(exc))
            return
        self._input_open = self._link is link and self._connected is True

    # -- the browser ---------------------------------------------------------

    async def _connect(self) -> None:
        self._next_connect = monotonic() + _RECONNECT_S
        self._workspace = await _workspace(self._websocket.app, self._row)
        link = None if self._workspace is None else await self._workspace.open_browser(self._row.id)
        if link is None:
            return
        self._link, self._connected = link, None
        self._known_tabs = self._told_tabs = self._frame_seq = None
        self._reader = asyncio.create_task(self._hear_browser(link))

    async def _hear_browser(self, link: BrowserLink) -> None:
        async for message in link.messages():
            await self._relay(message)
        # The browser is gone, and what it held went with it.
        self._shut_input()
        self._link, self._touched = None, False
        self._next_connect = monotonic() + _RECONNECT_S
        await link.close()
        await self._tell_state()

    async def _relay(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "frame":
            size = message.get("metadata") or {}
            self._frame_seq = message.get("seq")
            await self._tell({
                "type": "frame", "data": message.get("data"),
                "width": size.get("deviceWidth"), "height": size.get("deviceHeight"),
            })
        elif kind == "status":
            self._connected = bool(message.get("connected"))
            if not self._connected:
                self._shut_input()
                self._told_tabs = None      # the console forgets them with the browser
            await self._tell_state()
        elif kind == "clipboard" and self._copies_asked:      # unasked, it would replace what the person copied
            self._copies_asked -= 1
            if "text" in message:
                await self._tell({"type": "copied", "text": message["text"]})
            else:
                await self._problem(str(message.get("error") or "The selection could not be copied."))
        elif kind == "problem":      # a workspace program left something out
            await self._problem(str(message.get("message") or "Something from the browser could not be shown."))

    def _poll_tabs(self) -> None:
        if self._link is None or not self._connected or self._clearing or monotonic() < self._next_tabs:
            return
        if self._listing is not None and not self._listing.done():
            return
        self._next_tabs = monotonic() + _TABS_S
        self._listing = asyncio.create_task(self._list_tabs(self._link))

    async def _list_tabs(self, link: BrowserLink) -> None:
        try:
            data = await link.command("tab_list", timeout=_TAB_LIST_S)
        except BrowserCommandError:
            return      # a page that answers nothing costs this round only
        if self._link is not link or not self._connected:
            return
        tabs = [
            {"id": str(tab.get("tabId")), "title": tab.get("title") or "", "url": tab.get("url") or "",
             "active": bool(tab.get("active"))}
            for tab in data.get("tabs") or [] if isinstance(tab, dict)
        ]
        known, self._known_tabs = self._known_tabs, {tab["id"] for tab in tabs}
        opened = [tab for tab in tabs if known is not None and tab["id"] not in known and not tab["active"]]
        if opened and self._input_open and monotonic() - self._pressed_at <= _NEW_TAB_S:
            # The tool leaves a page a click opens behind the one in front.
            try:
                await link.command("tab_switch", tabId=opened[-1]["id"])
            except BrowserCommandError as exc:
                await self._problem(str(exc))
        if tabs != self._told_tabs:
            self._told_tabs = tabs
            await self._tell({"type": "tabs", "tabs": tabs})

    # -- from the console ----------------------------------------------------

    async def _hear_console(self) -> None:
        while True:
            message = await self._websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            try:
                said = _FROM_CONSOLE.validate_json(message.get("text") or "")
            except ValidationError:
                continue
            await self._obey(said)

    async def _obey(self, said: Any) -> None:
        """Pass on what the person did, and drop it without a word while the browser is not theirs."""
        if said.type == "shown":
            if self._link is not None and self._frame_seq is not None:
                await self._link.send({"type": "ack", "seq": self._frame_seq})
            return
        if said.type == "clear_sign_ins":
            # No browser has to be open for this one. Not queued: a waiting command would crowd it out, or hold it
            # until the agent has the browser again.
            if self._may_control and self._control is BrowserControl.PERSON and not self._clearing:
                self._clearing = True
                self._shut_input()
                with suppress(asyncio.QueueEmpty):
                    self._commands.get_nowait()      # what waits was for the browser that is about to close
                self._keep(self._clear_sign_ins())
            return
        link = self._link      # held here: the browser can end between two sends
        if not self._input_open or link is None:
            return
        if isinstance(said, _Go) and not _is_web(said.url):
            await self._problem("Only http and https addresses can be opened.")
            return
        self._touched = True
        if isinstance(said, _Go | _Tab) or said.type in ("back", "reload"):
            self._queue(*_command_for(said))
            return
        if isinstance(said, _Mouse | _Key) and said.kind == "down":
            self._pressed_at = monotonic()
        if said.type == "copy":
            self._copies_asked += 1
        for message in _for_browser(said):
            await link.send(message)

    def _queue(self, action: str, args: dict[str, Any]) -> None:
        # One waits behind the one that runs; what is pressed past that is dropped, not piled up.
        with suppress(asyncio.QueueFull):
            self._commands.put_nowait((action, args))

    async def _run_commands(self) -> None:
        while True:
            action, args = await self._commands.get()
            if not self._input_open or self._link is None:
                continue
            try:
                await self._link.command(action, **args)
            except BrowserCommandError as exc:
                await self._problem(str(exc))

    # -- the sign-ins --------------------------------------------------------

    def _keep(self, work: Coroutine[Any, Any, None]) -> None:
        """Run work on the sign-ins as a task of its own: the end of the view waits for it and does not cancel it."""
        task = asyncio.create_task(work)
        self._saves.add(task)
        task.add_done_callback(self._saves.discard)

    async def _clear_sign_ins(self) -> None:
        """Close the browser first: a running one still holds what is being cleared, and would save it again."""
        workspace, link, refused = self._workspace, self._link, ""
        self._touched = False      # before ``close``: a hand back meanwhile must not save what is being cleared
        try:
            if link is not None:
                try:
                    await link.command("close")
                except BrowserCommandError as exc:
                    refused = str(exc)
            cleared = workspace is not None      # a stopped one cannot be reached
            try:
                if workspace is not None:
                    await workspace.clear_sign_ins()
            except (OSError, PrimerError):
                cleared = False
            if not cleared:
                logger.warning("the sign-ins of the browser of session %s could not be cleared", self._row.id)
                await self._problem("The sign-ins could not be cleared.")
            if link is not None:
                # The tool ends as it answers, so a lost answer is usual: only a browser still there is worth a word.
                await asyncio.sleep(_LOOK_S)
                if refused and self._link is link and self._connected:
                    await self._problem(refused)
        finally:
            self._clearing = False      # left set, no input and no look at the tabs would ever open again

    def _save_sign_ins(self) -> None:
        if not self._touched or self._link is None or not self._connected:
            return
        self._touched = False
        self._keep(self._save(self._workspace, self._link))

    async def _save(self, workspace: Workspace, link: BrowserLink) -> None:
        try:
            await link.command("state_save", path=workspace.sign_in_path(), timeout=_SAVE_S)
            await workspace.protect_sign_ins()
        except (BrowserCommandError, OSError, PrimerError):
            logger.warning("the sign-ins of the browser of session %s were not saved", self._row.id)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@browser_router.get(
    "/sessions/{session_id}/browser",
    summary="Whether a session's browser is open, and whether you may control it",
    responses=common_responses(403, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def session_browser(
    request: Request,
    session_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
) -> SessionBrowserResponse:
    """Whether the agent's browser of a session answers, and whether you may take it over. Needs full access."""
    row = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.FULL)
    workspace = await _workspace(request.app, row)
    return SessionBrowserResponse(
        running=workspace is not None and await workspace.browser_answers(row.id),
        may_control=await terminal_allowed(request, row.workspace_id),
    )


@browser_router.post(
    "/sessions/{session_id}/browser/take_control",
    status_code=204,
    summary="Take over a session's browser",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def take_browser_control(
    request: Request,
    session_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
    event_bus=Depends(get_event_bus),
    claim_engine=Depends(get_claim_engine),
) -> None:
    """Pause the agent and stop what it is running, so that you can use its browser. Resume gives it back."""
    row = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.FULL)
    if not await terminal_allowed(request, row.workspace_id):
        raise AccessDeniedError("You may watch this browser, not control it.")
    await take_control(
        row,
        tasks=storage_provider.get_storage(ToolCallTask),
        deps=SessionInterruptDeps(storage_provider=storage_provider, event_bus=event_bus, claim_engine=claim_engine),
    )
    await recorder_for(storage_provider, event_bus).emit(
        "session.browser_taken",
        actor=actor_of(getattr(request.state, "actor", None)),
        workspace_id=row.workspace_id,
        session_id=row.id,
    )


def _refusal_before_the_session(websocket: WebSocket) -> tuple[int, str] | None:
    if not same_origin(websocket):
        return 4403, "forbidden_origin"
    if require_auth_ws(websocket) is None:
        return 4401, "auth_required"
    if require_user_ws(websocket) is None:
        return 4403, "forbidden_role"
    if getattr(websocket.app.state, "workspace_registry", None) is None:
        return 1011, "workspace_registry_unavailable"
    return None


@browser_router.websocket("/sessions/{session_id}/browser/live")
async def session_browser_live(websocket: WebSocket, session_id: str) -> None:
    """Pictures, tabs and who has the browser, out; the person's mouse, keys and addresses, in."""
    refusal, row = _refusal_before_the_session(websocket), None
    if refusal is None:
        try:
            row = await require_session(
                websocket.app.state.storage_provider, person_from_request(websocket), session_id, AccessLevel.FULL,
            )
        except NotFoundError:
            refusal = 4404, "session_not_found"
        except AccessDeniedError:
            refusal = 4403, "forbidden"
    await websocket.accept()
    if row is None:
        await websocket.close(code=refusal[0], reason=refusal[1])
        return
    await _LiveView(websocket, row).run()


__all__ = ["browser_router"]
