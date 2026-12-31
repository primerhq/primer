"""Primer's side of the machines' connections: one :class:`MachineHub` per API process holds the control connections it
was sent, makes calls over them and takes the workspace streams; the ``RunnerMachine`` row names the owner.

A stream outlives its control connection, and removing the machine's key ends it. What a runner sends is untrusted, and
no token, ticket, key or env value goes into a log line or an error here.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocket

from primer.int.storage_provider import StorageProvider
from primer.model.except_ import NotFoundError, PrimerError
from primer.model.runner import (
    CLOSE_BAD_MESSAGE,
    CLOSE_KEY_REMOVED,
    CLOSE_PROTOCOL_MISMATCH,
    CLOSE_SUPERSEDED,
    CLOSE_UNKNOWN_MACHINE,
    CONTROL_MESSAGES,
    PROTOCOL,
    AliveMessage,
    CallMessage,
    ChallengeMessage,
    HelloMessage,
    OpenStreamParams,
    ReportMessage,
    ResultMessage,
    RunnerMachine,
    RunnerReport,
    WelcomeMessage,
)
from primer.workspace.remote.proof import (
    InternalTickets,
    StreamTicket,
    mint_stream_ticket,
    verify_challenge,
)

log = logging.getLogger(__name__)

MAX_FRAME_BYTES = 1024 * 1024  # of one control message, either way
_HEARTBEAT_SECONDS = 15.0
_QUIET_SECONDS = 30.0  # a runner says it is alive every 10 s
_HELLO_SECONDS = 10.0
_STREAM_SECONDS = 30.0
_CLOSE_SECONDS = 5.0
_GOING_AWAY = 1001
_FAILED = 1011


class MachineCallError(PrimerError):
    """A call to a machine failed: ``code`` is the runner's (``not_found``, ``refused``, ``unavailable``, ``failed``) or
    ``unreachable``.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message, code=code)


async def _nothing(_provider_id: str) -> None:
    return None


class _Refused(Exception):
    """A runner's connection ends here, with this close code."""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass(eq=False)
class _Connection:
    provider_id: str
    websocket: WebSocket
    connection_id: str
    public_key: str
    report: RunnerReport
    last_frame: float
    calls: dict[str, asyncio.Future[ResultMessage]] = field(default_factory=dict)
    done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(eq=False)
class _Wanted:
    """A stream this hub asked a runner for and has not handed over yet."""

    connection: _Connection
    workspace_id: str
    arrived: asyncio.Future[WebSocket]
    claimed: bool = False


class MachineHub:
    """The machines connected to this process."""

    def __init__(
        self,
        storage_provider: StorageProvider,
        *,
        owner_url: Callable[[], str],
        secret: str,
        on_connected: Callable[[str], Awaitable[None]] = _nothing,
        heartbeat_seconds: float = _HEARTBEAT_SECONDS,
        quiet_seconds: float = _QUIET_SECONDS,
        hello_seconds: float = _HELLO_SECONDS,
        stream_seconds: float = _STREAM_SECONDS,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self._machines = storage_provider.get_storage(RunnerMachine)
        # Asked for at each use: a changed address then heals itself at the next heartbeat.
        self.owner_url = owner_url
        self.secret = secret
        self.on_connected = on_connected
        # Whom this process trusts when it passes a stream on over https; None: the system's authorities.
        self.tls = tls
        # How processes on other machines reached this one: None until one did, False once one came without https.
        self.peers_encrypted: bool | None = None
        # One reader per process: it remembers which tickets were used.
        self.internal_tickets = InternalTickets(secret)
        self._heartbeat_seconds = heartbeat_seconds
        self._quiet_seconds = quiet_seconds
        self._hello_seconds = hello_seconds
        self._stream_seconds = stream_seconds
        self._connections: dict[str, _Connection] = {}
        self._wanted: dict[str, _Wanted] = {}
        # By machine, not by connection, each with the key it was opened under: a reconnect replaces the connection.
        self._streams: dict[str, dict[WebSocket, str]] = {}
        self._watching: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._registering = asyncio.Lock()

    def note_peer(self, connection: HTTPConnection) -> None:
        """Note how another process of this deployment reached this one. On one machine both ends have the same address:
        nothing left it, so that does not count.
        """
        client = connection.client.host if connection.client else None
        if client is None or client == (connection.scope.get("server") or (None,))[0]:
            return
        if connection.url.scheme in ("https", "wss"):
            self.peers_encrypted = self.peers_encrypted is not False
        elif self.peers_encrypted is not False:
            self.peers_encrypted = False
            log.warning(
                "another primer process reached this one from %s without https; PRIMER_TLS_CERT_FILE and "
                "PRIMER_TLS_KEY_FILE make primer serve it", client,
            )

    def connected(self, provider_id: str) -> bool:
        """Whether this process holds the machine's connection."""
        return provider_id in self._connections

    # ----- one runner's control connection ----------------------------------

    async def serve(self, websocket: WebSocket) -> None:
        """One runner's control connection, from start to end."""
        await websocket.accept()
        try:
            connection = await self._welcome(websocket)
        except _Refused as refusal:
            await _close(websocket, refusal.code, refusal.reason)
            return
        if connection is None:
            return
        keeping = asyncio.create_task(self._keep_row(connection))
        try:
            await self._read(connection)
        except _Refused as refusal:
            await self._end(connection, refusal.code, refusal.reason)
        finally:
            keeping.cancel()
            self._forget(connection)
            try:
                await self._patch(connection, {"connection_id": None})
            except Exception as exc:  # noqa: BLE001 - the row goes stale in 45 s all the same
                log.warning("could not clear the row of machine %.64r: %s", connection.provider_id, type(exc).__name__)
            connection.done.set()

    async def _welcome(self, websocket: WebSocket) -> _Connection | None:
        """Challenge, hello, welcome. None when the runner went away instead."""
        nonce = secrets.token_urlsafe(32)
        await websocket.send_text(ChallengeMessage(nonce=nonce).model_dump_json())
        hello = await self._hello(websocket)
        if hello is None:
            return None
        machine = await self._machines.get(hello.provider_id)
        if (
            machine is None
            or machine.public_key is None
            or not verify_challenge(machine.public_key, hello.provider_id, nonce, hello.signature)
        ):
            raise _Refused(CLOSE_UNKNOWN_MACHINE, "unknown machine or key")
        connection = _Connection(
            provider_id=hello.provider_id,
            websocket=websocket,
            connection_id=secrets.token_urlsafe(16),
            public_key=machine.public_key,
            report=hello.report,
            last_frame=asyncio.get_running_loop().time(),
        )
        if not await self._take_over(connection):
            return None
        task = asyncio.create_task(self.on_connected(connection.provider_id))
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return connection

    async def _hello(self, websocket: WebSocket) -> HelloMessage | None:
        try:
            async with asyncio.timeout(self._hello_seconds):
                hello = await _receive(websocket)
        except TimeoutError:
            raise _Refused(CLOSE_BAD_MESSAGE, "no hello in time") from None
        if hello is None:
            return None
        if not isinstance(hello, HelloMessage):
            raise _Refused(CLOSE_BAD_MESSAGE, "expected a hello")
        if hello.protocol != PROTOCOL:
            raise _Refused(CLOSE_PROTOCOL_MISMATCH, f"primer speaks protocol {PROTOCOL}, the runner {hello.protocol}")
        return hello

    async def _take_over(self, connection: _Connection) -> bool:
        """Name this connection in the row, welcome the runner and end an older connection held here."""
        from primer.api.version import APP_VERSION  # here: primer.api imports the app, which imports this module

        # One at a time, so that the connection the row names is the one this process keeps.
        async with self._registering:
            try:
                written = await self._machines.patch_if(
                    connection.provider_id,
                    {
                        "connection_id": connection.connection_id,
                        "owner_url": self.owner_url(),
                        "last_seen_at": datetime.now(UTC).isoformat(),
                        "report": connection.report.model_dump(mode="json"),
                    },
                    where={"public_key": [connection.public_key]},
                )
            except NotFoundError:
                written = None
            if written is None:
                raise _Refused(CLOSE_UNKNOWN_MACHINE, "unknown machine or key")
            try:
                welcome = WelcomeMessage(connection_id=connection.connection_id, primer_version=APP_VERSION)
                await connection.websocket.send_text(welcome.model_dump_json())
            except Exception:  # noqa: BLE001 - it has gone
                await self._patch(connection, {"connection_id": None})
                return False
            older = self._connections.get(connection.provider_id)
            self._connections[connection.provider_id] = connection
        if older is not None:
            await self._end(older, CLOSE_SUPERSEDED, "another connection with this key")
        return True

    async def _read(self, connection: _Connection) -> None:
        loop = asyncio.get_running_loop()
        while (message := await _receive(connection.websocket)) is not None:
            connection.last_frame = loop.time()
            if isinstance(message, ResultMessage):
                waiting = connection.calls.get(message.id)  # an answer to no call of ours is ignored
                if waiting is not None and not waiting.done():
                    waiting.set_result(message)
            elif isinstance(message, ReportMessage):
                if message.report != connection.report:
                    connection.report = message.report
                    try:
                        await self._patch(connection, {"report": message.report.model_dump(mode="json")})
                    except Exception as exc:  # noqa: BLE001 - the next report may get through
                        log.warning(
                            "could not store the report of machine %.64r: %s",
                            connection.provider_id, type(exc).__name__,
                        )
            elif not isinstance(message, AliveMessage):
                raise _Refused(CLOSE_BAD_MESSAGE, "not a message a runner sends now")

    async def _keep_row(self, connection: _Connection) -> None:
        """Write ``last_seen_at`` while the machine is heard from; end a connection the row no longer names."""
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            try:
                if loop.time() - connection.last_frame <= self._quiet_seconds:
                    if await self._patch(
                        connection,
                        {"last_seen_at": datetime.now(UTC).isoformat(), "owner_url": self.owner_url()},
                    ):
                        continue
                    machine = await self._machines.get(connection.provider_id)
                else:  # quiet: not written as seen, but a removed key still closes it
                    machine = await self._machines.get(connection.provider_id)
                    if machine is not None and (machine.connection_id, machine.public_key) == (
                        connection.connection_id, connection.public_key,
                    ):
                        continue
            except Exception as exc:  # noqa: BLE001 - the next beat may work
                log.warning("could not keep the row of machine %.64r: %s", connection.provider_id, type(exc).__name__)
                continue
            if machine is None or machine.public_key != connection.public_key:
                self._forget(connection)  # no further call while its streams are closed
                await self._revoke(connection.provider_id, None if machine is None else machine.public_key)
                await self._end(connection, CLOSE_KEY_REMOVED, "this machine's key was removed")
            else:
                await self._end(connection, CLOSE_SUPERSEDED, "another connection with this key")
            return

    async def _patch(self, connection: _Connection, changes: dict[str, Any]) -> bool:
        """Write this connection's row; False when the row is not this connection's any more."""
        try:
            written = await self._machines.patch_if(
                connection.provider_id,
                changes,
                where={"connection_id": [connection.connection_id], "public_key": [connection.public_key]},
            )
        except NotFoundError:
            return False
        return written is not None

    def _forget(self, connection: _Connection) -> None:
        """Take the connection out of use and fail the calls that wait on it."""
        if self._connections.get(connection.provider_id) is connection:
            del self._connections[connection.provider_id]
        for waiting in connection.calls.values():
            if not waiting.done():
                waiting.set_exception(_lost())

    async def _end(self, connection: _Connection, code: int, reason: str) -> None:
        self._forget(connection)
        await _close(connection.websocket, code, reason)

    async def drop(self, provider_id: str, code: int) -> None:
        """Close the machine's connection now, if this process holds it; with 4410, its streams here too."""
        connection = self._connections.get(provider_id)
        if connection is not None:
            await self._end(connection, code, "closed by primer")
        if code == CLOSE_KEY_REMOVED:
            await self._revoke(provider_id, None)

    async def _revoke(self, provider_id: str, kept_key: str | None) -> None:
        """End every stream of this machine, open or on its way, that was not opened under ``kept_key``."""
        for stream_id, wanted in list(self._wanted.items()):
            if wanted.connection.provider_id == provider_id and wanted.connection.public_key != kept_key:
                del self._wanted[stream_id]
                if not wanted.arrived.done():
                    wanted.arrived.set_exception(
                        MachineCallError("unreachable", "the machine's key was removed")
                    )
        stale = [stream for stream, key in self._streams.get(provider_id, {}).items() if key != kept_key]
        for stream in stale:
            stream.state.revoked.set()  # whoever passes it on stops now, whether or not a close can be sent
        await asyncio.gather(*(_close(stream, CLOSE_KEY_REMOVED) for stream in stale))

    async def _watch_streams(self) -> None:
        """Re-read the key of every machine with an open stream: its connection may be gone, or be elsewhere."""
        while self._streams:
            await asyncio.sleep(self._heartbeat_seconds)
            for provider_id in list(self._streams):
                try:
                    machine = await self._machines.get(provider_id)
                except Exception as exc:  # noqa: BLE001 - the next check may work
                    log.warning("could not check the key of machine %.64r: %s", provider_id, type(exc).__name__)
                    continue
                await self._revoke(provider_id, None if machine is None else machine.public_key)

    async def aclose(self) -> None:
        connections = list(self._connections.values())
        streams = [stream for held in self._streams.values() for stream in held]
        if self._watching is not None:
            self._watching.cancel()
            await asyncio.gather(self._watching, return_exceptions=True)
        # All together under one limit: peers that read nothing cost the shutdown that time once, not once each.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_CLOSE_SECONDS):
                await asyncio.gather(
                    *(self._end(connection, _GOING_AWAY, "primer is shutting down") for connection in connections),
                    *(_close(stream, _GOING_AWAY) for stream in streams),
                )
                for connection in connections:
                    await connection.done.wait()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.warning("a task of the machine hub ended with %s", type(error).__name__)

    # ----- calls ------------------------------------------------------------

    async def call(self, provider_id: str, method: str, params: BaseModel, *, timeout: float) -> dict[str, Any]:
        """Ask the machine for one thing and return its answer's value."""
        connection = self._connection(provider_id)
        try:
            async with asyncio.timeout(timeout):
                return await self._call(connection, method, params)
        except TimeoutError:
            raise MachineCallError("unreachable", "the machine did not answer in time") from None

    def _connection(self, provider_id: str) -> _Connection:
        connection = self._connections.get(provider_id)
        if connection is None:
            raise MachineCallError("unreachable", "the machine is not connected to this process")
        return connection

    async def _call(self, connection: _Connection, method: str, params: BaseModel) -> dict[str, Any]:
        call = CallMessage(id=secrets.token_urlsafe(16), method=method, params=params.model_dump(mode="json"))
        frame = call.model_dump_json()
        if len(frame.encode()) > MAX_FRAME_BYTES:  # the runner would close its connection over it
            raise MachineCallError("refused", "the request is too large to send to a machine")
        waiting: asyncio.Future[ResultMessage] = asyncio.get_running_loop().create_future()
        connection.calls[call.id] = waiting
        try:
            try:
                await connection.websocket.send_text(frame)
            except Exception:  # noqa: BLE001 - whatever a socket raises once it is closed
                raise _lost() from None
            result = await waiting
        finally:
            connection.calls.pop(call.id, None)
            if waiting.done() and not waiting.cancelled():
                waiting.exception()  # read, so that asyncio does not report it
        if not result.ok:
            if result.error is None:
                raise MachineCallError("failed", "the machine gave no reason")
            raise MachineCallError(result.error.code, result.error.message)
        return result.value if isinstance(result.value, dict) else {}

    # ----- streams ----------------------------------------------------------

    async def open_stream(self, provider_id: str, workspace_id: str, env: dict[str, str]) -> WebSocket:
        """The runner's end of a new stream (give it back with :meth:`release`); ``stream.state.revoked`` is set on key
        removal.
        """
        connection = self._connection(provider_id)
        stream_id = secrets.token_urlsafe(16)
        ticket = mint_stream_ticket(self.secret, StreamTicket(provider_id, workspace_id, stream_id, self.owner_url()))
        wanted = _Wanted(connection, workspace_id, asyncio.get_running_loop().create_future())
        # Wanted from before the call: the runner answers once its stream is up, so the stream usually comes first.
        self._wanted[stream_id] = wanted
        try:
            async with asyncio.timeout(self._stream_seconds):
                params = OpenStreamParams(workspace_id=workspace_id, stream_id=stream_id, ticket=ticket, env=env)
                await self._call(connection, "open_stream", params)
                stream = await wanted.arrived
        except BaseException as exc:
            if not wanted.arrived.done():
                wanted.arrived.cancel()
            elif not wanted.arrived.cancelled() and wanted.arrived.exception() is None:
                await self._discard(wanted.arrived.result())
            if isinstance(exc, TimeoutError):
                raise MachineCallError("unreachable", "the machine opened no stream in time") from None
            raise
        finally:
            self._wanted.pop(stream_id, None)
        return stream

    async def adopt_stream(self, ticket: StreamTicket, websocket: WebSocket) -> bool:
        """Accept a stream this hub asked for. False, with the socket not accepted, when it is unknown or used."""
        wanted = self._wanted.get(ticket.stream_id)
        if (
            wanted is None
            or wanted.claimed
            or (wanted.connection.provider_id, wanted.workspace_id) != (ticket.provider_id, ticket.workspace_id)
        ):
            return False
        wanted.claimed = True
        websocket.state.released = asyncio.Event()
        websocket.state.revoked = asyncio.Event()
        websocket.state.provider_id = ticket.provider_id
        await websocket.accept()
        if wanted.arrived.done():  # given up on, or its key removed, while it was being accepted
            websocket.state.released.set()
            await _close(websocket, _FAILED)
            return True
        # From here a removed key closes it, whatever becomes of the connection that asked for it.
        self._streams.setdefault(ticket.provider_id, {})[websocket] = wanted.connection.public_key
        if self._watching is None or self._watching.done():
            self._watching = asyncio.create_task(self._watch_streams())
        wanted.arrived.set_result(websocket)
        return True

    def release(self, stream: WebSocket) -> None:
        """The stream's user is done with it: the route that holds it returns."""
        streams = self._streams.get(stream.state.provider_id, {})
        streams.pop(stream, None)
        if not streams:
            self._streams.pop(stream.state.provider_id, None)
        stream.state.released.set()

    async def _discard(self, stream: WebSocket) -> None:
        await _close(stream, _FAILED)
        self.release(stream)


def _lost() -> MachineCallError:
    return MachineCallError("unreachable", "the connection to the machine was lost")


async def _receive(websocket: WebSocket) -> Any:
    """The next control message, or None when the runner has gone. Anything else ends the connection."""
    event = await websocket.receive()
    if event["type"] == "websocket.disconnect":
        return None
    text = event.get("text")
    if text is None or len(text.encode()) > MAX_FRAME_BYTES:
        raise _Refused(CLOSE_BAD_MESSAGE, "not a control message")
    try:
        return CONTROL_MESSAGES.validate_json(text)  # keeps the input out of its errors
    except ValidationError:
        raise _Refused(CLOSE_BAD_MESSAGE, "not a control message") from None


async def _close(websocket: WebSocket, code: int, reason: str = "") -> None:
    # It may be closed already; and a peer that stopped reading makes a close wait for ever.
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_CLOSE_SECONDS):
            await websocket.close(code=code, reason=reason)


__all__ = ["MAX_FRAME_BYTES", "MachineCallError", "MachineHub"]
