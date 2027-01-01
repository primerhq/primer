"""Workspace terminal WebSocket, ``/v1/workspaces/{workspace_id}/terminal?cols=&rows=``: a browser to a PTY (local, or
proxied to the runtime).

Binary frames are raw pty bytes. Text frames are JSON: ``{"resize": {"cols", "rows"}}`` in, ``{"exit": code}`` once out,
then close.
It is a real shell, so admin-only by default: a non-admin needs FULL access, the workspace's ``terminal_user_access``
toggle and at least the ``user`` role. Closes: 4401 unauthenticated, 4403 another origin or role, 1011 no PTY path.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any, Protocol

from fastapi import APIRouter, Query, WebSocket
from fastapi.requests import HTTPConnection

from primer.access.person import person_from_request
from primer.access.workspaces import WorkspaceAccessWatch, require_workspace
from primer.api.deps import require_auth_ws, require_role_ws, require_user_ws
from primer.api.ws_origin import same_origin
from primer.model.access import AccessLevel
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.workspace.runtime.protocol import ErrorCode
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError

logger = logging.getLogger(__name__)

terminal_router = APIRouter(tags=["workspace-terminal"])


# ---------------------------------------------------------------------------
# Uniform PTY session surface (local host + runtime proxy both satisfy it)
# ---------------------------------------------------------------------------


class _TerminalPty(Protocol):
    """The shape the endpoint drives — implemented by the local host and the
    runtime-proxy adapter alike."""

    async def start(self) -> None: ...
    def output(self) -> AsyncIterator[bytes]: ...
    async def write(self, data: bytes) -> None: ...
    async def resize(self, cols: int, rows: int) -> None: ...
    async def close(self) -> None: ...
    @property
    def exit_code(self) -> int | None: ...


class _RuntimePtyAdapter:
    """Adapt a :class:`RuntimePtyHandle` (container proxy) to :class:`_TerminalPty`."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self._exit_code: int | None = None

    async def start(self) -> None:
        # The handle is already open (open_pty was awaited during resolve).
        return None

    async def output(self) -> AsyncIterator[bytes]:
        # Known limit: any runtime WebSocket drop ends a container terminal (no PTY resume protocol), reported as
        # ``{"exit": -1}``; the user reopens it.
        async for frame in self._handle.events():
            if frame.kind == "data":
                yield frame.data
            elif frame.kind == "exit":
                self._exit_code = frame.code
                return

    async def write(self, data: bytes) -> None:
        try:
            await self._handle.stdin(data)
        except RuntimeOpError as exc:
            # The runtime refused the input (stdin queue full while the program is not reading) or the pty is gone: drop
            # it, as the local terminal does. The output stream decides when the terminal ends.
            logger.warning("terminal: the runtime refused stdin: %s", exc)

    async def resize(self, cols: int, rows: int) -> None:
        try:
            await self._handle.resize(cols, rows)
        except RuntimeOpError as exc:
            # As for input: a refused request ends nothing by itself. The console asks for a size as soon as its
            # socket is open, before a runtime without a terminal has been heard.
            logger.warning("terminal: the runtime refused a resize: %s", exc)

    async def close(self) -> None:
        await self._handle.close()

    @property
    def exit_code(self) -> int | None:
        return self._exit_code


async def _default_resolve_pty(
    workspace: Any, *, cols: int, rows: int,
) -> _TerminalPty | None:
    """A local workspace (``root``) hosts the PTY in-process, a runtime-backed one (``sandbox.open_pty``) is proxied;
    otherwise ``None``.
    """
    from primer.workspace.local.pty_host import LocalPtySession
    from primer.workspace.local.workspace import LocalWorkspace

    if isinstance(workspace, LocalWorkspace):
        return LocalPtySession(
            root=workspace.real_root,
            cols=cols,
            rows=rows,
            env=getattr(workspace, "_env", None),
            # A non-privileged template's shell runs in the platform sandbox, a privileged one unwrapped.
            template=getattr(workspace, "template", None),
        )

    sandbox = getattr(workspace, "sandbox", None)
    open_pty = getattr(sandbox, "open_pty", None)
    if open_pty is not None:
        handle = await open_pty(cols=cols, rows=rows)
        return _RuntimePtyAdapter(handle)

    return None


async def terminal_allowed(conn: HTTPConnection, workspace_id: str) -> bool:
    """Who may type into this workspace: an admin, or the ``user`` role where the workspace opens its terminal to users.

    The level on the workspace is checked apart. The row is read only for a non-admin.
    """
    if require_role_ws(conn, "admin") is not None:
        return True
    if require_user_ws(conn) is None:
        return False
    row = await conn.app.state.workspace_registry.get_workspace_row(workspace_id)
    return bool(row.terminal_user_access)


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@terminal_router.websocket("/workspaces/{workspace_id}/terminal")
async def workspace_terminal_ws(
    websocket: WebSocket,
    workspace_id: str,
    cols: int = Query(80, ge=1, le=1000),
    rows: int = Query(24, ge=1, le=1000),
) -> None:
    """Bidirectional terminal stream for a workspace."""
    if not same_origin(websocket):
        await websocket.accept()
        await websocket.close(code=4403, reason="forbidden_origin")
        return

    # Auth: middleware populates websocket.state.user from the session
    # cookie. Close 4401 (mirrors the chat WS) when absent.
    if require_auth_ws(websocket) is None:
        await websocket.accept()
        await websocket.close(code=4401, reason="auth_required")
        return

    registry = getattr(websocket.app.state, "workspace_registry", None)
    if registry is None:
        await websocket.accept()
        await websocket.close(code=1011, reason="workspace_registry_unavailable")
        return

    # Needs FULL on the workspace (admins pass by role): a stranger gets the 4404 of a missing one, a lower level 4403.
    person = person_from_request(websocket)  # type: ignore[arg-type]
    if not person.is_admin:
        try:
            await require_workspace(
                websocket.app.state.storage_provider, person, workspace_id, AccessLevel.FULL,
            )
        except NotFoundError:
            await websocket.accept()
            await websocket.close(code=4404, reason="workspace_not_found")
            return
        except AccessDeniedError:
            await websocket.accept()
            await websocket.close(code=4403, reason="forbidden")
            return

    # Resolve the live workspace handle (404-close on missing/destroyed).
    try:
        workspace = await registry.get_workspace(workspace_id)
    except NotFoundError:
        await websocket.accept()
        await websocket.close(code=4404, reason="workspace_not_found")
        return

    if not await terminal_allowed(websocket, workspace_id):
        await websocket.accept()
        await websocket.close(code=4403, reason="forbidden_role")
        return

    resolver = getattr(
        websocket.app.state, "terminal_pty_resolver", _default_resolve_pty,
    )
    # Accept FIRST, then open the PTY inside the block that closes it: opened earlier, a client gone meanwhile left the
    # shell running.
    await websocket.accept()
    session: _TerminalPty | None = None
    recv_task: asyncio.Future[None] | None = None
    send_task: asyncio.Future[None] | None = None
    try:
        try:
            session = await resolver(workspace, cols=cols, rows=rows)
        except Exception:  # noqa: BLE001 - resolve failure must not 500 the socket
            logger.exception("terminal: failed to open PTY for %s", workspace_id)
            await websocket.close(code=1011, reason="terminal_open_failed")
            return

        if session is None:
            # Workspace kind supports neither a local nor a runtime PTY.
            await websocket.close(code=1011, reason="terminal_unsupported")
            return

        try:
            await session.start()
        except Exception:  # noqa: BLE001
            logger.exception("terminal: PTY start failed for %s", workspace_id)
            await websocket.close(code=1011, reason="terminal_start_failed")
            return

        # Re-checked on every input: a revoke or downgrade below full closes the shell.
        watch = WorkspaceAccessWatch(websocket.app.state.storage_provider, person, workspace_id, AccessLevel.FULL)
        recv_task = asyncio.ensure_future(_recv_loop(websocket, session, watch))
        send_task = asyncio.ensure_future(_send_loop(websocket, session))
        done, pending = await asyncio.wait(
            [recv_task, send_task], return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        for task in done:
            # Consume the finished task's exception (e.g. the runtime
            # rejected pty_open) so it never logs as "never retrieved".
            if not task.cancelled():
                task.exception()
    finally:
        # The handler can be cancelled while it waits (the auth middleware ends a connection whose account was disabled): the two loops
        # must not be left running behind it.
        for task in (recv_task, send_task):
            if task is not None and not task.done():
                task.cancel()
        # Always tear the PTY down on disconnect (child terminated, fd freed).
        if session is not None:
            await session.close()


async def _recv_loop(websocket: WebSocket, session: _TerminalPty, watch: WorkspaceAccessWatch | None = None) -> None:
    """Browser → PTY: binary frames = stdin; text frames = JSON control. Each input first re-checks ``watch`` (the connect gate's level)."""
    while True:
        message = await websocket.receive()
        if message.get("type") == "websocket.disconnect":
            return
        if watch is not None:
            try:
                await watch.check()
            except NotFoundError:
                await websocket.close(code=4404, reason="workspace_not_found")
                return
            except AccessDeniedError:
                await websocket.close(code=4403, reason="forbidden")
                return
        data = message.get("bytes")
        if data is not None:
            await session.write(data)
            continue
        text = message.get("text")
        if text is None:
            continue
        try:
            control = json.loads(text)
        except (ValueError, TypeError):
            continue
        resize = control.get("resize") if isinstance(control, dict) else None
        if isinstance(resize, dict):
            try:
                await session.resize(int(resize["cols"]), int(resize["rows"]))
            except (KeyError, TypeError, ValueError):
                continue


async def _send_loop(websocket: WebSocket, session: _TerminalPty) -> None:
    """PTY → browser: output bytes as binary frames; ``{"exit": code}`` at end."""
    try:
        async for chunk in session.output():
            await websocket.send_bytes(chunk)
    except RuntimeOpError as exc:
        # A runtime without a terminal (Windows) refuses the open, and says so only here, after the accept.
        if exc.code != ErrorCode.EUNSUPPORTED:
            raise
        await websocket.close(code=1011, reason="terminal_unsupported")
        return
    code = session.exit_code if session.exit_code is not None else -1
    try:
        await websocket.send_json({"exit": code})
        await websocket.close()
    except Exception:  # noqa: BLE001 — socket may already be gone
        pass


__all__ = ["terminal_allowed", "terminal_router"]
