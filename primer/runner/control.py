"""The runner's control connection: it dials out, proves who it is by signing primer's challenge, serves calls and says
it is alive; primer ends it for good with one of four close codes.

No token, ticket, key or env value reaches a log line or answer: an unknown error is named by type, never by message.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import platform
import random
import ssl
import time
import traceback
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from enum import Enum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ValidationError

from primer.model.except_ import ConfigError, NotFoundError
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
    CreateParams,
    DestroyParams,
    HelloMessage,
    OpenStreamParams,
    ReportMessage,
    ResultError,
    ResultMessage,
    RunnerReport,
    WelcomeMessage,
)
from primer.runner import keys, streams
from primer.runner.policy import KindUnavailable, PolicyRefusal
from primer.runner.settings import RunnerSettings
from primer.workspace.remote.proof import MachineKey, public_key_text, sign_challenge, sign_new_key

if TYPE_CHECKING:  # never at the top: it brings the Docker adapter with it
    from primer.runner.workspaces import MachineWorkspaces

log = logging.getLogger(__name__)

try:
    _VERSION = version("primer-ai")
except PackageNotFoundError:  # a source tree with nothing installed
    _VERSION = "0.0.0+dev"

_MAX_FRAME_BYTES = 1024 * 1024
_MAX_CALL_ID = 64
_MAX_ERROR_CHARS = 2000
_HANDSHAKE_SECONDS = 30.0
_CLOSE_SECONDS = 5.0
_PING_SECONDS = 30.0  # aiohttp's own ping: without it a dead link looks like a quiet one
_ALIVE_SECONDS = 10.0
_REPORT_SECONDS = 60.0
_LONGEST_PAUSE = 15.0  # a connected runner sends every 10 s: a longer pause saves nothing and delays its return
_SETTLED_SECONDS = 60.0  # a connection that lasted this long starts the pauses again at 1 s
# How long "unknown machine" is not final for an older key: primer may have taken the new one and its answer been lost.
_LOST_ANSWER_SECONDS = 600.0
_UNREADABLE = "primer-runner cannot read this call"
_PARAMS: dict[str, type[BaseModel]] = {
    "create": CreateParams,
    "destroy": DestroyParams,
    "open_stream": OpenStreamParams,
}

#: ``carry(...)`` runs one workspace stream to its end, calling ``opened()`` once both ends connect.
Carry = Callable[..., Awaitable[None]]


class StopReason(Enum):
    """Why ``run_control`` returned; the value is primer's close code."""

    STOPPED = None
    UNKNOWN_MACHINE = CLOSE_UNKNOWN_MACHINE
    SUPERSEDED = CLOSE_SUPERSEDED
    KEY_REMOVED = CLOSE_KEY_REMOVED
    PROTOCOL_MISMATCH = CLOSE_PROTOCOL_MISMATCH

    @property
    def advice(self) -> str:
        """What happened and what to do about it, for the machine's owner."""
        return _ADVICE[self]


_FOR_GOOD = frozenset(reason.value for reason in StopReason if reason.value is not None)

_ADVICE = {
    StopReason.STOPPED: "Stopped.",
    StopReason.UNKNOWN_MACHINE: (
        "primer does not know this machine or its key. Create a join token for it in primer, then run: "
        "primer-runner join <primer-url> --again"
    ),
    StopReason.SUPERSEDED: (
        "Another primer-runner connected with this machine's key, so this one stops. Run only one for each machine. "
        "If you did not start the other one, create a new join token in primer: that removes the key."
    ),
    StopReason.KEY_REMOVED: (
        "This machine was disconnected in primer, which removed its key. To connect it again, create a join token, "
        "then run: primer-runner join <primer-url> --again"
    ),
    StopReason.PROTOCOL_MISMATCH: (
        "primer and this runner speak different versions of the connection. Upgrade the runner with: "
        "uv tool upgrade primer-ai"
    ),
}


@dataclass(frozen=True)
class Identity:
    """What ``join`` gave this machine."""

    provider_id: str
    machine_name: str
    private_key: MachineKey = field(repr=False)


def ssl_context(settings: RunnerSettings) -> ssl.SSLContext:
    """The system's certificate authorities, and the owner's private one when ``ca_file`` names it."""
    context = ssl.create_default_context()
    if settings.ca_file is not None:
        context.load_verify_locations(settings.ca_file)
    return context


async def run_control(
    settings: RunnerSettings,
    identity: Identity,
    workspaces: MachineWorkspaces,
    *,
    stop: asyncio.Event,
    carry: Carry = streams.carry,
    sleep: Callable[[float], Coroutine[Any, Any, None]] = asyncio.sleep,
    jitter: Callable[[], float] | None = None,
    clock: Callable[[], float] = time.monotonic,
    key_folder: Path | None = None,
) -> StopReason:
    """Stay connected to primer until ``stop`` is set or primer ends it for good. An Ed25519 key in ``key_folder`` is
    replaced on the way.
    """
    connector = aiohttp.TCPConnector(ssl=ssl_context(settings))
    async with aiohttp.ClientSession(connector=connector) as session:
        control = _Control(
            settings, identity, workspaces, session,
            carry=carry, sleep=sleep, jitter=jitter or (lambda: random.uniform(0.5, 1.5)), clock=clock,
            key_folder=key_folder,
        )
        try:
            return await control.run(stop)
        finally:
            await control.aclose()


class _Control:
    def __init__(
        self,
        settings: RunnerSettings,
        identity: Identity,
        workspaces: MachineWorkspaces,
        session: aiohttp.ClientSession,
        *,
        carry: Carry,
        sleep: Callable[[float], Coroutine[Any, Any, None]],
        jitter: Callable[[], float],
        clock: Callable[[], float],
        key_folder: Path | None,
    ) -> None:
        self._settings = settings
        self._identity = identity
        self._workspaces = workspaces
        self._session = session
        self._carry = carry
        self._sleep = sleep
        self._jitter = jitter
        self._clock = clock
        self._key_folder = key_folder
        self._refused_since: float | None = None
        self._connected_at: float | None = None
        # Calls and streams outlive their connection: a dropped link does not cancel a running create.
        self._tasks: set[asyncio.Task[Any]] = set()

    async def aclose(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self, stop: asyncio.Event) -> StopReason:
        pause = 1.0
        while not stop.is_set():
            self._connected_at = None
            code = await _unless_stopped(stop, self._connect_once())
            if self._is_final(code):
                return StopReason(code)
            if stop.is_set():
                break
            if self._connected_at is not None and self._clock() - self._connected_at >= _SETTLED_SECONDS:
                pause = 1.0
            log.warning("not connected to primer; trying again in about %.0f s", pause)
            await _unless_stopped(stop, self._sleep(pause * self._jitter()))
            pause = min(pause * 2, _LONGEST_PAUSE)
        return StopReason.STOPPED

    def _is_final(self, code: int | None) -> bool:
        if code != CLOSE_UNKNOWN_MACHINE or self._older_key() is None:
            return code in _FOR_GOOD
        if self._refused_since is None:
            self._refused_since = self._clock()
        return self._clock() - self._refused_since >= _LOST_ANSWER_SECONDS

    def _older_key(self) -> Ed25519PrivateKey | None:
        """The key this run still has to trade."""
        key = self._identity.private_key
        return key if self._key_folder is not None and isinstance(key, Ed25519PrivateKey) else None

    async def _connect_once(self) -> int | None:
        """One connection, from start to close. The close code, or None when there was none."""
        url = self._url("/v1/runners/connect")
        try:
            await self._replace_older_key()
            async with self._session.ws_connect(
                url,
                proxy=streams.proxy_for(url),
                # Above the frame limit, so that a frame over it is refused with our own code.
                max_msg_size=4 * _MAX_FRAME_BYTES,
                heartbeat=_PING_SECONDS,
                timeout=aiohttp.ClientWSTimeout(ws_close=_CLOSE_SECONDS),
            ) as ws:
                await self._serve(ws)
                return ws.close_code
        except (aiohttp.ClientError, OSError) as exc:  # TimeoutError is an OSError
            # The type only: an error's text can hold the proxy's address with its password.
            status = getattr(exc, "status", None)
            log.warning("cannot reach primer: %s%s", type(exc).__name__, f" (HTTP {status})" if status else "")
            return None

    async def _replace_older_key(self) -> None:
        """Trade an Ed25519 key for an ML-DSA one. No answer or a 5xx is raised, so that it is asked again before the old
        key is tried: primer may have taken the new one.
        """
        old = self._older_key()
        if old is None:
            return
        try:
            new = keys.next_key(self._key_folder)
        except OSError as exc:
            log.warning("cannot make a new key for this machine (%s); it keeps the one it has", type(exc).__name__)
            return
        if new is None:
            return
        provider_id, public_key = self._identity.provider_id, public_key_text(new)
        body = {
            "provider_id": provider_id,
            "public_key": public_key,
            "signature": sign_new_key(old, provider_id, public_key),
        }
        async with self._session.post(
            f"{self._settings.primer_url.rstrip('/')}/v1/runners/key",
            json=body,
            proxy=streams.proxy_for(self._url("/v1/runners/key")),
            timeout=aiohttp.ClientTimeout(total=_HANDSHAKE_SECONDS),
            allow_redirects=False,
        ) as answer:
            if answer.status >= 500:
                answer.raise_for_status()
            if answer.status != 204:  # 404: an older primer
                log.info("primer took no new key from this machine (HTTP %d); it keeps the one it has", answer.status)
                return
        self._identity = replace(self._identity, private_key=new)
        with contextlib.suppress(OSError):  # the next start then finds both files and asks again
            keys.save_key(self._key_folder, new)
        log.info("this machine has a new key")

    async def _serve(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        report = await self._handshake(ws)
        if report is None:
            return
        self._connected_at = self._clock()
        self._refused_since = None
        keeping = [
            asyncio.create_task(self._keep_alive(ws)),
            asyncio.create_task(self._keep_reporting(ws, report)),
        ]
        try:
            async for frame in ws:
                if frame.type == aiohttp.WSMsgType.ERROR:
                    return
                if frame.type != aiohttp.WSMsgType.TEXT:
                    log.warning("ignored a binary frame from primer")
                elif _too_big(frame.data):
                    await ws.close(code=CLOSE_BAD_MESSAGE)
                    return
                else:
                    self._receive(ws, frame.data)
        finally:
            for task in keeping:
                task.cancel()
            await asyncio.gather(*keeping, return_exceptions=True)

    async def _handshake(self, ws: aiohttp.ClientWebSocketResponse) -> RunnerReport | None:
        """Answer the challenge and wait for the welcome. None when the connection ended instead."""
        challenge = await self._expect(ws, ChallengeMessage)
        if challenge is None:
            return None
        if challenge.protocol != PROTOCOL:  # primer is the one that refuses it, with 4426
            log.warning("primer speaks protocol %d, this runner speaks %d", challenge.protocol, PROTOCOL)
        report = await self._report()
        hello = HelloMessage(
            provider_id=self._identity.provider_id,
            protocol=PROTOCOL,
            signature=sign_challenge(self._identity.private_key, self._identity.provider_id, challenge.nonce),
            report=report,
        )
        await self._send(ws, hello)
        welcome = await self._expect(ws, WelcomeMessage)
        if welcome is None:
            return None
        log.info("connected to primer %r", welcome.primer_version[:50])
        return report

    async def _expect[T: BaseModel](self, ws: aiohttp.ClientWebSocketResponse, kind: type[T]) -> T | None:
        frame = await ws.receive(timeout=_HANDSHAKE_SECONDS)
        if frame.type != aiohttp.WSMsgType.TEXT:
            return None
        message = None if _too_big(frame.data) else _read(frame.data)
        if not isinstance(message, kind):
            log.warning("primer sent something this runner did not expect; is one of the two out of date?")
            await ws.close(code=CLOSE_BAD_MESSAGE)
            return None
        return message

    def _receive(self, ws: aiohttp.ClientWebSocketResponse, data: str) -> None:
        message = _read(data)
        if isinstance(message, CallMessage):
            self._spawn(self._answer(ws, message))
        elif message is None and (call_id := _call_id(data)) is not None:
            self._spawn(self._send(ws, _refusal(call_id, "failed", _UNREADABLE)))
        else:
            log.warning("ignored a message from primer that this runner does not understand")

    async def _answer(self, ws: aiohttp.ClientWebSocketResponse, call: CallMessage) -> None:
        try:
            params = _PARAMS[call.method].model_validate(call.params)
        except ValidationError:
            await self._send(ws, _refusal(call.id, "failed", _UNREADABLE))
            return
        try:
            value = await self._perform(params)
        except NotFoundError as exc:
            result = _refusal(call.id, "not_found", str(exc))
        except PolicyRefusal as exc:
            result = _refusal(call.id, "refused", str(exc))
        except KindUnavailable as exc:
            result = _refusal(call.id, "unavailable", str(exc))
        except Exception as exc:  # noqa: BLE001 - every call gets an answer
            _log_failure(f"{call.method} of workspace {params.workspace_id!r}", exc)
            text = str(exc) if isinstance(exc, ConfigError) else type(exc).__name__
            result = _refusal(call.id, "failed", text)
        else:
            result = ResultMessage(id=call.id, ok=True, value=value)
        await self._send(ws, result)

    async def _perform(self, params: BaseModel) -> dict[str, Any] | None:
        if isinstance(params, CreateParams):
            return (await self._workspaces.create(params)).model_dump(mode="json")
        if isinstance(params, DestroyParams):
            await self._workspaces.destroy(params.workspace_id)
        else:
            await self._open_stream(params)
        return None

    async def _open_stream(self, params: OpenStreamParams) -> None:
        """Start the stream and return once it is up, so that primer hears when it cannot be."""
        opened = asyncio.Event()
        stream = self._spawn(
            self._carry(
                self._workspaces,
                params,
                streams_url=self._url("/v1/runners/streams"),
                session=self._session,
                opened=opened.set,
            )
        )
        waiting = asyncio.create_task(opened.wait())
        try:
            await asyncio.wait({stream, waiting}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiting.cancel()
        if not opened.is_set():
            stream.result()
            raise ConfigError("the stream ended before it was up")

    async def _keep_alive(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            await self._sleep(_ALIVE_SECONDS)
            await self._send(ws, AliveMessage())

    async def _keep_reporting(self, ws: aiohttp.ClientWebSocketResponse, sent: RunnerReport) -> None:
        while True:
            await self._sleep(_REPORT_SECONDS)
            try:
                report = await self._report()
            except Exception as exc:  # noqa: BLE001 - the next check may work
                _log_failure("the report", exc)
                continue
            if report != sent and await self._send(ws, ReportMessage(report=report)):
                sent = report

    async def _report(self) -> RunnerReport:
        return RunnerReport(
            runner_version=_VERSION,
            os=f"{platform.system()} {platform.release()}",
            arch=platform.machine() or "unknown",
            kinds=await self._workspaces.kinds(),
            sandbox=self._workspaces.sandbox(),
            workspace_ids=self._workspaces.ids(),
            recent_workspace_ids=self._workspaces.recent_ids(),
        )

    async def _send(self, ws: aiohttp.ClientWebSocketResponse, message: BaseModel) -> bool:
        """Whether it went out. A link that is gone is noticed where it is read."""
        try:
            await ws.send_str(message.model_dump_json())
        except (aiohttp.ClientError, OSError, RuntimeError):
            return False
        return True

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.warning("a task ended with %s", type(error).__name__)

    def _url(self, path: str) -> str:
        parts = urlsplit(self._settings.primer_url)
        scheme = "wss" if parts.scheme == "https" else "ws"
        return f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}{path}"


async def _unless_stopped[T](stop: asyncio.Event, work: Coroutine[Any, Any, T]) -> T | None:
    """What ``work`` returns, or None with ``work`` cancelled when ``stop`` is set first."""
    doing = asyncio.create_task(work)
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({doing, stopping}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopping.cancel()
        if not doing.done():
            doing.cancel()
            await asyncio.wait({doing})
    return None if doing.cancelled() else doing.result()


def _too_big(data: str) -> bool:
    return len(data.encode()) > _MAX_FRAME_BYTES


def _read(data: str) -> Any:
    """The control message in a frame, or None. CONTROL_MESSAGES keeps the input out of its errors."""
    try:
        return CONTROL_MESSAGES.validate_json(data)
    except ValidationError:
        return None


def _call_id(data: str) -> str | None:
    """The id to answer when a frame is a call that cannot be read."""
    try:
        frame = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(frame, dict) or frame.get("type") != "call":
        return None
    call_id = frame.get("id")
    return call_id if isinstance(call_id, str) and 0 < len(call_id) <= _MAX_CALL_ID else None


def _refusal(call_id: str, code: str, message: str) -> ResultMessage:
    return ResultMessage(id=call_id, ok=False, error=ResultError(code=code, message=message[:_MAX_ERROR_CHARS]))


def _log_failure(what: str, exc: BaseException) -> None:
    """Where it failed, not what it said: an error's message may repeat an environment value or a token."""
    name = type(exc).__name__
    if isinstance(exc, OSError) and exc.strerror:
        name = f"{name} ({exc.strerror})"
    if (cause := exc.__cause__ or exc.__context__) is not None:
        name = f"{name}, caused by {type(cause).__name__}"
    log.error("%s failed: %s\n%s", what, name, "".join(traceback.format_tb(exc.__traceback__)))
