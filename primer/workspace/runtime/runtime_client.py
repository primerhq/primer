"""Worker-side WebSocket client for the workspace runtime: multiplexed requests and streaming ops, automatic reconnect
with back-off and a 15-second heartbeat.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import stat
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import aiohttp

from primer.common.own_time import off_the_clock
from primer.int.sandbox import ExecResult, FileStat, OutputTooLargeError
from primer.model.except_ import NotFoundError, WorkspaceUnreachableError
from primer.workspace.browser_link import BrowserCommandError
from primer.workspace.local.tools.exec_ import (
    _HEAD_BYTES,
    _TAIL_BYTES,
    _assemble_stream,
)
from primer.workspace.runtime.protocol import PROTOCOL_VERSION, ErrorCode, OpName, Request

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChangeEvent:
    """A filesystem change notification pushed by a ``watch_start`` subscription."""

    path: str
    event: str  # "modify" | "delete" | "create"
    mtime: float | None = None
    size: int | None = None


@dataclass(frozen=True)
class PtyOutput:
    """One PTY frame: ``kind`` ``"data"`` (``data`` holds output bytes) or ``"exit"`` (``code`` holds the return
    code).
    """

    kind: str  # "data" | "exit"
    data: bytes = b""
    code: int | None = None


class RuntimeError(Exception):
    """An error response from the runtime server."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ConnectionLost(RuntimeError, WorkspaceUnreachableError):
    """The connection dropped under a command, download or request, so how it ended is not known.

    Also a :class:`~primer.model.except_.WorkspaceUnreachableError`: an unhandled one is a tool error or a 503, not a
    bare 500 or a result that reads as finished. ``final``: the client was closed and never connects again, so nobody
    may wait for it.
    """

    __str__ = Exception.__str__

    def __init__(self, message: str, *, final: bool = False) -> None:
        super().__init__(ErrorCode.EPROTOCOL, message)
        self.final = final


# The requests that ask for a change: one whose answer never came may still have been carried out.
_CHANGES = frozenset({
    OpName.WRITE_FILE, OpName.WRITE_FILE_CAS, OpName.APPEND_LINE, OpName.DELETE, OpName.STATE_COMMIT, OpName.PTY_STDIN,
})


def _parse_file_stat(raw: dict[str, Any]) -> FileStat:
    """Convert a protocol FileStat dict to the sandbox-level :class:`FileStat`."""
    is_dir: bool = bool(raw.get("is_dir", False))
    # The runtime always sends the full st_mode; a stand-in needs the type bits too, or SandboxWorkspace refuses the file.
    mode = int(raw.get("mode", (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)))
    mtime_raw = raw.get("mtime", 0.0)
    if isinstance(mtime_raw, (int, float)):
        modified_at = datetime.fromtimestamp(float(mtime_raw), tz=timezone.utc)
    else:
        modified_at = datetime.now(tz=timezone.utc)
    return FileStat(
        # Linux allows names that are no text. One of those must not make its whole folder unreadable.
        path=raw["path"].encode("utf-8", "replace").decode(),
        kind="dir" if is_dir else "symlink" if stat.S_ISLNK(mode) else "file",
        size_bytes=int(raw.get("size", 0)),
        mode=mode,
        modified_at=modified_at,
    )


_STREAM_CLOSED = object()  # signals that the stream has ended normally

# Large file reads arrive as one message (aiohttp's 4 MiB default would drop the socket); keep a bound, never unlimited.
_MAX_WS_MSG_SIZE = 256 * 1024 * 1024  # 256 MiB

#: The longest line :meth:`RuntimeClient.converse` holds.
MAX_LINE_BYTES = 16 * 1024 * 1024

_BROWSER_S = 5.0    # a look at the browser must not hang on a runtime that says nothing


class _CappedStream:
    """One exec stream's kept bytes: a head and tail like the local exec tool's, with an omitted-bytes marker.

    Every chunk still drains, so a printing command never blocks; only what is retained is bounded.
    """

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail = bytearray()
        self.dropped = 0

    def add(self, chunk: bytes) -> None:
        if not chunk:
            return
        room = _HEAD_BYTES - len(self._head)
        if room > 0:
            self._head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            # Count only bytes actually discarded: the tail keeps its last _TAIL_BYTES.
            troom = _TAIL_BYTES - len(self._tail)
            if troom < len(chunk):
                self.dropped += len(chunk) - troom
            self._tail += chunk
            del self._tail[:-_TAIL_BYTES]

    def data(self) -> bytes:
        return _assemble_stream(bytes(self._head), bytes(self._tail), self.dropped)


class RuntimeClient:
    """A WebSocket client of the runtime protocol at ``url`` with bearer ``token``, or through ``dial``.

    ``dial`` (a remote machine) is called before the first connect and every reconnect; ``NotFoundError`` from it means
    the workspace is gone, any other error is retried. ``find_url`` is asked for the address instead of ``url`` at each
    connect: a container that started again has another host port. ``is_gone`` is asked whether a 404 on a reconnect
    means that the workspace is gone; without it, it does.
    """

    _HEARTBEAT_INTERVAL_S: float = 15.0
    _HEARTBEAT_MAX_MISSED: int = 3
    # How long a health request (ping, inspect, heartbeat) waits, connect included, so a silent runtime cannot hold a
    # caller.
    _HEALTH_TIMEOUT_S: float = 10.0
    _RECONNECT_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)

    def __init__(
        self,
        *,
        url: str,
        token: str,
        protocol_version: str = PROTOCOL_VERSION,
        dial: Callable[[], Awaitable[Any]] | None = None,
        find_url: Callable[[], Awaitable[str]] | None = None,
        is_gone: Callable[[], Awaitable[bool]] | None = None,
        connect_wait_s: float | None = None,
    ) -> None:
        self._url = url
        self._token = token
        self._dial = dial
        self._find_url = find_url
        self._is_gone = is_gone
        #: How long a request waits for a dropped connection to come back; ``None``: until it does or the client closes.
        self._connect_wait_s = connect_wait_s
        #: When the wait for the current outage ends (loop time); ``None`` while nothing has had to wait for it.
        self._give_up_at: float | None = None
        self._protocol_version = protocol_version

        # Pending single-shot futures: req_id → Future
        self._pending: dict[int, asyncio.Future[Any]] = {}
        # Active stream queues: req_id → Queue  (items are raw dicts or _STREAM_CLOSED)
        self._streams: dict[int, asyncio.Queue[Any]] = {}
        self._next_req_id: int = 1

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._session: aiohttp.ClientSession | None = None

        # Background tasks
        self._receive_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        # Fire-and-forget sends (the ``exec_cancel`` of an exec that was left early), held so the loop does not drop a
        # task nobody awaits; each removes itself when done and ``aclose`` cancels what is left.
        self._background_tasks: set[asyncio.Task[None]] = set()

        self._closed = False
        # Set on a 404 handshake (the workspace is gone): reconnecting cannot succeed, and a client cache evicts it on
        # ``gone``.
        self._gone = False
        self._connected = asyncio.Event()
        # Set while the WS is down; the reconnect loop waits on it, so an idle client has no wakeups.
        self._disconnected = asyncio.Event()
        # Set by ``aclose``: wakes requests waiting for a connection that cannot come back.
        self._closed_event = asyncio.Event()
        self._lock = asyncio.Lock()
        # The reconnect loop's next or running attempt, as those who asked for one see it (``reconnect_now``), and
        # what cuts its back-off short.
        self._attempt: asyncio.Future[None] | None = None
        self._retry_now = asyncio.Event()

        # The version the server confirmed at hello; "0.0" until then.
        self._negotiated_version: str = "0.0"
        # The workspace root the hello named; None until then and for a runtime that does not send it.
        self._hello_workspace_root: str | None = None


    async def connect(self) -> None:
        """Open the WS, handshake and start the background tasks (idempotent)."""
        if self._closed:
            raise RuntimeError(ErrorCode.EPROTOCOL, "Client is closed")
        if self._connected.is_set():
            return
        async with self._lock:
            if self._connected.is_set():
                return
            await self._do_connect()
            self._reconnect_task = asyncio.create_task(
                self._reconnect_loop(), name="runtime-reconnect"
            )

    async def aclose(self) -> None:
        """Shut down the client and close all in-flight operations."""
        self._closed = True
        self._closed_event.set()
        self._connected.clear()
        self._disconnected.set()  # wake a reconnect loop parked on the idle wait: it then sees _closed and stops

        for task in (self._receive_task, self._heartbeat_task, self._reconnect_task, *self._background_tasks):
            if task and not task.done():
                task.cancel()

        if self._ws and not self._ws.closed:
            await self._ws.close()

        if self._session and not self._session.closed:
            await self._session.close()

        self._fail_all_pending("Client closed")


    @property
    def negotiated_version(self) -> str:
        """The server's protocol version from the last hello (``"0.0"`` until one); use it, not ours, for capability
        checks.
        """
        return self._negotiated_version

    @property
    def workspace_root(self) -> str | None:
        """The workspace root the runtime named at hello, or ``None`` (not connected, or a runtime that does not send
        it).
        """
        return self._hello_workspace_root

    @property
    def gone(self) -> bool:
        """``True`` once a 404 handshake confirmed the workspace is destroyed; a gone client has closed itself."""
        return self._gone

    @property
    def connected(self) -> bool:
        """Whether a connection is up now."""
        return self._connected.is_set()

    async def reconnect_now(self) -> None:
        """Connect now, skipping the back-off: the reconnect loop's own attempt (never a second), shared by all who ask.

        A caller that gives up leaves it running.
        """
        if self._connected.is_set():
            return
        if self._closed or self._reconnect_task is None or self._reconnect_task.done():
            raise RuntimeError(ErrorCode.EPROTOCOL, "Client closed")
        attempt = self._attempt
        if attempt is None:
            attempt = self._new_attempt()
            self._retry_now.set()
        await asyncio.shield(attempt)

    def _new_attempt(self) -> asyncio.Future[None]:
        self._attempt = attempt = asyncio.get_running_loop().create_future()
        # Nobody may be waiting: an attempt the loop made for itself must not be reported as "never retrieved".
        attempt.add_done_callback(lambda done: done.cancelled() or done.exception())
        return attempt


    async def ping(self) -> None:
        """A ``health`` request bounded by ``_HEALTH_TIMEOUT_S`` (``TimeoutError`` past it); raises when down or
        ``ok=false``.
        """
        await self._send_request(OpName.HEALTH, {}, timeout=self._HEALTH_TIMEOUT_S)

    async def read_file(
        self, path: str, *, offset: int | None = None, limit: int | None = None
    ) -> bytes:
        """The file's bytes, or ``limit`` bytes from ``offset``.

        ``offset`` goes on the wire only from protocol 1.5 and ``limit`` from 1.8; an older runtime gets the whole file,
        sliced here (same bytes). With 1.8 the frame is bounded, so a big file cannot drop the connection.
        """
        send_offset = bool(offset) and self._runtime_has((1, 5))
        send_limit = limit is not None and self._runtime_has((1, 8))
        args: dict[str, Any] = {"path": path}
        if send_offset:
            args["offset"] = offset
        if send_limit:
            args["limit"] = limit
        result = await self._send_request(OpName.READ_FILE, args)
        data = base64.b64decode(result["content_b64"])
        if not send_offset:
            data = data[offset:] if offset else data
        if not send_limit and limit is not None:
            data = data[:limit]
        return data

    async def write_file(
        self, path: str, content: bytes, *, mode: int | None = None
    ) -> None:
        args: dict[str, Any] = {
            "path": path,
            "content_b64": base64.b64encode(content).decode(),
        }
        if mode is not None:
            args["mode"] = mode
        await self._send_request(OpName.WRITE_FILE, args)

    async def append_line(self, path: str, line: bytes) -> int:
        """Atomically append *line* to *path*. Returns the byte offset."""
        result = await self._send_request(
            OpName.APPEND_LINE,
            {"path": path, "line_b64": base64.b64encode(line).decode()},
        )
        return int(result["byte_offset"])

    async def list_dir(self, path: str) -> list[FileStat]:
        result = await self._send_request(OpName.LIST_DIR, {"path": path})
        return [_parse_file_stat(e) for e in result["entries"]]

    async def stat(self, path: str) -> FileStat | None:
        result = await self._send_request(OpName.STAT, {"path": path})
        raw = result.get("stat")
        return _parse_file_stat(raw) if raw is not None else None

    async def resolve(self, path: str) -> str | None:
        """Where ``path`` leads with every link followed, also when nothing is there; ``None`` when the runtime is too old to say."""
        return (await self._send_request(OpName.STAT, {"path": path})).get("resolved")

    async def delete(self, path: str) -> None:
        await self._send_request(OpName.DELETE, {"path": path})

    async def _require_1_8(self, op: str) -> None:
        """Refuse *op* locally (EUNSUPPORTED) on a runtime below 1.8, after waiting for the connection to learn its
        version.
        """
        await self._wait_until_connected()
        if not self._runtime_has((1, 8)):
            raise RuntimeError(
                ErrorCode.EUNSUPPORTED,
                f"{op} needs runtime protocol 1.8 (runtime reported {self._negotiated_version})",
            )

    async def walk(
        self,
        path: str,
        *,
        max_entries: int = 25000,
        timeout_s: float = 30.0,
    ) -> tuple[list[dict[str, Any]], bool]:
        """One recursive walk (protocol 1.8): ``(entries, truncated)``, entries ``{path, is_dir, size, mtime}`` relative
        to it.
        """
        await self._require_1_8("walk")
        result = await self._send_request(
            OpName.WALK,
            {"path": path, "max_entries": max_entries, "timeout_s": timeout_s},
            timeout=timeout_s + 10,  # the runtime enforces its own deadline; this is the backstop
        )
        return result["entries"], bool(result.get("truncated", False))

    async def search(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        output_mode: str = "files_with_matches",
        context: int = 0,
        multiline: bool = False,
        case_insensitive: bool = False,
        skip: tuple[str, ...] = (),
        max_files: int = 2000,
        max_file_bytes: int = 1 << 20,
        max_matches: int = 5000,
        head_limit: int | None = None,
        max_output_bytes: int | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """One recursive regex search in the runtime (protocol 1.8), lines shaped like ``grep_text`` with workspace
        paths.

        Lines are bounded before they are sent; the runtime uses ``regex`` under a per-line timeout (a bad pattern:
        EPROTOCOL).
        """
        await self._require_1_8("search")
        args: dict[str, Any] = {
            "path": path,
            "pattern": pattern,
            "output_mode": output_mode,
            "context": context,
            "multiline": multiline,
            "case_insensitive": case_insensitive,
            "skip": list(skip),
            "max_files": max_files,
            "max_file_bytes": max_file_bytes,
            "max_matches": max_matches,
            "timeout_s": timeout_s,
        }
        if glob is not None:
            args["glob"] = glob
        if head_limit is not None:
            args["head_limit"] = head_limit
        if max_output_bytes is not None:
            args["max_output_bytes"] = max_output_bytes
        return await self._send_request(
            OpName.SEARCH, args, timeout=timeout_s + 10,
        )

    async def write_file_cas(
        self,
        path: str,
        expected: bytes,
        content: bytes,
        *,
        mode: int | None = None,
    ) -> bool:
        """Compare-and-swap write (protocol 1.8): False when the bytes differ from *expected*, ENOENT for a missing
        file.

        Only the SHA-256 of *expected* goes on the wire.
        """
        await self._require_1_8("write_file_cas")
        args: dict[str, Any] = {
            "path": path,
            "expected_sha256": hashlib.sha256(expected).hexdigest(),
            "content_b64": base64.b64encode(content).decode(),
        }
        if mode is not None:
            args["mode"] = mode
        result = await self._send_request(OpName.WRITE_FILE_CAS, args)
        return bool(result.get("applied", False))

    async def state_commit(
        self,
        *,
        files: dict[str, bytes],
        deletes: list[str],
        message: str,
        allow_empty: bool = False,
    ) -> str:
        """Commit file changes to the state repo; returns the SHA."""
        args: dict[str, Any] = {
            "files": {p: base64.b64encode(b).decode() for p, b in files.items()},
            "deletes": list(deletes),
            "message": message,
            "allow_empty": allow_empty,
        }
        result = await self._send_request(OpName.STATE_COMMIT, args)
        return result["sha"]

    async def state_read(self, paths: list[str]) -> dict[str, bytes | None]:
        """Files at the state repo's HEAD as path -> bytes (``None`` when missing)."""
        result = await self._send_request(OpName.STATE_READ, {"paths": list(paths)})
        out: dict[str, bytes | None] = {}
        for p, v in result["files"].items():
            out[p] = base64.b64decode(v) if v is not None else None
        return out

    async def state_history(
        self,
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
        with_files: bool = False,
    ) -> list[dict]:
        """Recent state repo commits, filtered by session or agent trailer."""
        args: dict[str, Any] = {
            "limit": limit,
            "session_id": session_id,
            "agent_id": agent_id,
        }
        if with_files and self._runtime_has((1, 6)):
            args["with_files"] = True
        result = await self._send_request(OpName.STATE_HISTORY, args)
        return result["commits"]

    async def state_show_commit(self, sha: str) -> dict:
        """Inspect a state commit only on runtimes advertising protocol 1.6+."""
        if not self._runtime_has((1, 6)):
            raise NotImplementedError("State commit diffs require runtime protocol 1.6 or newer")
        return await self._send_request(OpName.STATE_SHOW_COMMIT, {"sha": sha})

    async def archive(self, paths: list[str]) -> AsyncIterator[bytes]:  # type: ignore[override]
        """Stream a tar archive.  Yields raw binary chunks."""
        req_id = self._alloc_req_id()
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[req_id] = q
        try:
            await self._send_raw(
                Request(req_id=req_id, op=OpName.ARCHIVE, args={"paths": paths})
            )
            async for item in self._iter_stream(req_id, q):
                if isinstance(item, dict):
                    # The runtime refuses the op (no runtime implements it): surface that instead of waiting for ever.
                    if "ok" in item and not item["ok"]:
                        err = item.get("error") or {}
                        raise RuntimeError(err.get("code", ErrorCode.EPROTOCOL), err.get("message", "archive failed"))
                    event = item.get("event")
                    if event == "archive_done":
                        return
                    # binary chunk arrived via _receive_loop as bytes
                    data_b64 = item.get("data_b64")
                    if data_b64:
                        yield base64.b64decode(data_b64)
                elif isinstance(item, (bytes, bytearray)):
                    yield bytes(item)
            # ``archive_done`` returns above: the stream ending without it leaves part of an archive.
            raise ConnectionLost("Connection lost: the connection to the workspace dropped before the archive was complete")
        finally:
            self._streams.pop(req_id, None)

    async def _exec_events(
        self, req_id: int, args: dict[str, Any], abort: asyncio.Event | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Run an EXEC and yield each ``(event, payload)`` up to ``exit``; an ``abort`` ends them early. Use it under
        ``aclosing``.

        Leaving before the runtime has had its say (cancel, abort, close) leaves the command running and holding the write
        lock, so it is told to stop on the connection it went out on.
        """
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[req_id] = q
        sent_on: aiohttp.ClientWebSocketResponse | None = None
        finished = False

        def record_the_connection(ws: aiohttp.ClientWebSocketResponse) -> None:
            """Called with the socket in the same synchronous segment as the write, before the send is awaited: a cancel
            during the send must still know the command may be running.
            """
            nonlocal sent_on
            # A disconnect while waiting for the connection closed this stream too: sent now, the command would run
            # unheard.
            if self._streams.get(req_id) is not q:
                raise ConnectionLost("Connection lost before the command was sent; it did not run")
            sent_on = ws

        try:
            await self._send_raw(Request(req_id=req_id, op=OpName.EXEC, args=args), before_send=record_the_connection)
            async for item in self._iter_stream(req_id, q, abort=abort):
                if not isinstance(item, dict):
                    continue
                # An {"ok": false} frame (request rejected) must surface, not wait for an exit event.
                if "ok" in item and not item["ok"]:
                    finished = True
                    err = item.get("error") or {}
                    raise RuntimeError(
                        err.get("code", ErrorCode.EPROTOCOL),
                        err.get("message", "exec failed"),
                    )
                event = item.get("event")
                finished = event == "exit"
                # Event envelope: the payload is under the nested "data" key (top level as a fallback).
                yield event, item.get("data") if isinstance(item.get("data"), dict) else item
                if finished:
                    return
        finally:
            self._streams.pop(req_id, None)
            if sent_on is not None and not finished:
                self._cancel_exec_in_background(req_id, sent_on)

        if not (abort is not None and abort.is_set()):
            raise ConnectionLost(
                "Connection lost: the connection to the workspace dropped before the command finished;"
                " it may have run, or may still be running"
            )

    async def exec(  # noqa: A003
        self,
        cmd: str | list[str],
        *,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float | None = None,
        stdin: bytes | None = None,
        abort: asyncio.Event | None = None,
        access: str = "write",
        writes: list[str] | None = None,
        browser_session: str | None = None,
        browser_state: str | None = None,
    ) -> ExecResult:
        """Run *cmd* in the container; stdout and stderr are kept capped per stream while every chunk still drains.

        A timeout raises :class:`TimeoutError` (the Sandbox contract); a drop before the exit event raises
        :class:`ConnectionLost`; an ``abort`` returns what arrived, with exit code -1.
        """
        # The runtime wants an argv LIST (a bare string would be split per character), so a string command goes to a
        # shell.
        argv: list[str] = ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        args: dict[str, Any] = {"cmd": argv}
        if workdir is not None:
            args["workdir"] = workdir
        if env is not None:
            args["env"] = env
        if timeout_s is not None:
            args["timeout_s"] = timeout_s
        if stdin is not None:
            args["stdin_b64"] = base64.b64encode(stdin).decode()
        # Only send access/writes when non-default so a 1.1 runtime (which
        # ignores unknown keys) sees an identical request to before.
        if access != "write":
            args["access"] = access
        if writes:
            args["writes"] = list(writes)
        if browser_session is not None:
            args["browser_session"] = browser_session
            args["browser_state"] = browser_state

        stdout_cap = _CappedStream()
        stderr_cap = _CappedStream()
        exit_code = -1
        t_start = time.monotonic()
        async with contextlib.aclosing(self._exec_events(self._alloc_req_id(), args, abort)) as events:
            async for event, payload in events:
                if event == "stdout":
                    stdout_cap.add(base64.b64decode(payload.get("data_b64", "")))
                elif event == "stderr":
                    stderr_cap.add(base64.b64decode(payload.get("data_b64", "")))
                elif event == "exit":
                    exit_code = int(payload.get("code", -1))
                    if payload.get("timed_out"):
                        # The runtime already killed the group: raise TimeoutError as the contract promises.
                        raise TimeoutError(
                            "exec timed out"
                            + (
                                f" after {timeout_s:g}s"
                                if timeout_s is not None
                                else " at the runtime's default timeout"
                            )
                        )
        duration = time.monotonic() - t_start
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout_cap.data().decode(errors="replace"),
            stderr=stderr_cap.data().decode(errors="replace"),
            duration_seconds=duration,
        )

    async def converse(
        self,
        cmd: list[str],
        *,
        first: bytes,
        answer: Callable[[bytes], Awaitable[bytes]],
        timeout_s: float,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult | None:
        """See :meth:`Sandbox.converse`; ``None`` from a runtime below protocol 1.10."""
        await self._wait_until_connected()
        if not self._runtime_has((1, 10)):
            return None
        args: dict[str, Any] = {
            "cmd": cmd, "access": "read", "stdin_open": True, "stdin_b64": base64.b64encode(first).decode(),
        }
        if workdir is not None:
            args["workdir"] = workdir
        if env is not None:
            args["env"] = env
        req_id = self._alloc_req_id()
        stdout = bytearray()
        stderr_cap = _CappedStream()
        exit_code = -1
        t_start = time.monotonic()
        async with asyncio.timeout(timeout_s) as clock, contextlib.aclosing(self._exec_events(req_id, args)) as events:
            async for event, payload in events:
                data = base64.b64decode(payload.get("data_b64", ""))
                if event == "stderr":
                    stderr_cap.add(data)
                elif event == "exit":
                    exit_code = int(payload.get("code", -1))
                elif event == "stdout":
                    stdout += data
                    if len(stdout) > MAX_LINE_BYTES:
                        raise OutputTooLargeError(f"the command wrote more than {MAX_LINE_BYTES} bytes without a new line")
                    if b"\n" in data:       # one line at a time: nothing follows it before its answer
                        line, _, stdout = stdout.partition(b"\n")
                        await self._send_input(req_id, await off_the_clock(clock, answer(bytes(line))))
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr_cap.data().decode(errors="replace"),
            duration_seconds=time.monotonic() - t_start,
        )

    async def _send_input(self, req_id: int, data: bytes) -> None:
        """More input for the command requested under *req_id*. Where it has ended or the connection is lost, its events say
        so.
        """
        try:
            await self._send_request(
                OpName.EXEC_STDIN, {"target_req_id": req_id, "data_b64": base64.b64encode(data).decode()},
            )
        except RuntimeError as exc:
            if exc.code != ErrorCode.ENOENT and not isinstance(exc, ConnectionLost):
                raise

    async def watch(
        self,
        paths: list[str],
        events: list[str],
    ) -> AsyncIterator[ChangeEvent]:  # type: ignore[override]
        """Yield filesystem change events until the iterator is closed or the connection drops."""
        req_id = self._alloc_req_id()
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[req_id] = q
        try:
            await self._send_raw(
                Request(
                    req_id=req_id,
                    op=OpName.WATCH_START,
                    args={"paths": paths, "events": events},
                )
            )
            async for item in self._iter_stream(req_id, q):
                if not isinstance(item, dict):
                    continue
                event = item.get("event")
                if event == "watch_open":
                    continue
                if event == "watch_closed":
                    return
                if event == "change":
                    # Details are under the envelope's "data" (top level as a fallback).
                    payload = item.get("data") if isinstance(item.get("data"), dict) else item
                    yield ChangeEvent(
                        path=payload.get("path", ""),
                        event=payload.get("change_event", "modify"),
                        mtime=payload.get("mtime"),
                        size=payload.get("size"),
                    )
        finally:
            self._streams.pop(req_id, None)

    async def events_subscribe(
        self,
        *,
        kinds: list[str] | None = None,
        path_prefixes: list[str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Lifecycle events until closed or dropped: ``file_changed`` dicts (the watch machinery) and ``exec_started``
        and ``exec_exited`` from ``ws_event`` frames.
        """
        req_id = self._alloc_req_id()
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[req_id] = q
        try:
            args: dict[str, Any] = {}
            if kinds is not None:
                args["kinds"] = kinds
            if path_prefixes is not None:
                args["path_prefixes"] = path_prefixes
            await self._send_raw(
                Request(
                    req_id=req_id,
                    op=OpName.EVENTS_SUBSCRIBE,
                    args=args,
                )
            )
            async for item in self._iter_stream(req_id, q):
                if not isinstance(item, dict):
                    continue
                event = item.get("event")
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                if event == "ws_event" and data.get("kind"):
                    yield dict(data)
                    continue
                if event == "change":
                    yield {
                        "kind": "file_changed",
                        "path": data.get("path", ""),
                        "mtime": data.get("mtime"),
                        "size": data.get("size"),
                    }
                    continue
                if event == "watch_closed":
                    return
                # watch_open / ok acks: skip
        finally:
            self._streams.pop(req_id, None)

    async def open_pty(
        self,
        *,
        cmd: list[str] | None = None,
        cols: int = 80,
        rows: int = 24,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ) -> "RuntimePtyHandle":
        """Open a PTY and return its handle; ``stdin``, ``resize`` and ``close`` are requests naming the open op's
        ``req_id``.
        """
        req_id = self._alloc_req_id()
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[req_id] = q

        args: dict[str, Any] = {"cols": cols, "rows": rows}
        if cmd is not None:
            args["cmd"] = cmd
        if workdir is not None:
            args["workdir"] = workdir
        if env is not None:
            args["env"] = env

        try:
            await self._send_raw(Request(req_id=req_id, op=OpName.PTY_OPEN, args=args))
        except BaseException:
            self._streams.pop(req_id, None)     # nobody will read this stream: the open never went out
            raise
        return RuntimePtyHandle(self, req_id, q)

    async def browser_answers(self, session_id: str) -> bool:
        """Whether the session's browser serves there (1.9). No connection, or an older runtime, is "no": nothing is
        sent or logged for it.
        """
        if not self.connected or not self._runtime_has((1, 9)):
            return False
        try:
            result = await self._send_request(OpName.BROWSER_ANSWERS, {"session": session_id}, timeout=_BROWSER_S)
        except (RuntimeError, TimeoutError):
            return False
        return result.get("running") is True

    async def open_browser(self, session_id: str) -> "RuntimeBrowserLink | None":
        """A live link to the session's browser (1.9), ``None`` where none is open."""
        if not self.connected or not self._runtime_has((1, 9)):
            return None
        req_id = self._alloc_req_id()
        # shortcut: unbounded. The tool sends a picture only once the last is acked, so only a program posing as the
        # browser can pile messages up here; give it a bound if that is seen.
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[req_id] = q
        link = RuntimeBrowserLink(self, req_id, q)
        opened = False
        try:
            async with asyncio.timeout(_BROWSER_S):
                await self._send_raw(Request(req_id=req_id, op=OpName.BROWSER_OPEN, args={"session": session_id}))
                first = await q.get()
            opened = isinstance(first, dict) and first.get("event") == "browser_open"
            if not opened:
                self._streams.pop(req_id, None)     # refused, or the connection went: nothing is there to close
        except (RuntimeError, TimeoutError):
            pass
        finally:
            if not opened:
                await link.close()      # also stops one the runtime is still opening
        return link if opened else None

    async def _post(self, op: OpName, args: dict[str, Any]) -> None:
        """A request whose answer nobody reads, so that input does not wait a round trip for each; dropped without a
        connection.
        """
        if not self.connected:
            return
        with contextlib.suppress(RuntimeError):
            await self._send_raw(Request(req_id=self._alloc_req_id(), op=op, args=args))


    def _alloc_req_id(self) -> int:
        rid = self._next_req_id
        self._next_req_id += 1
        return rid

    async def _send_request(self, op: OpName, args: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        """Send one request and wait: ``RuntimeError`` on ok=false, ``ConnectionLost`` on a drop, ``TimeoutError`` past
        *timeout*.
        """
        req_id = self._alloc_req_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        try:
            async with asyncio.timeout(timeout):
                await self._send_raw(Request(req_id=req_id, op=op, args=args))
                try:
                    return await fut
                except ConnectionLost as lost:
                    may = "; the change it asked for may still have been made" if op in _CHANGES else ""
                    raise ConnectionLost(f"{lost}: the {op.value} request got no answer{may}", final=lost.final) from lost
        finally:
            self._pending.pop(req_id, None)
            if fut.done() and not fut.cancelled():
                # A lost connection may have set the future's error already and nobody awaits it, so mark it retrieved.
                fut.exception()

    async def _wait_until_connected(self) -> None:
        """Wait for the connection; fail when the client is closed or gone, which never gets one back.

        With ``connect_wait_s`` one outage is waited for once, then every request fails at once until connected; none is
        sent.
        """
        if self._closed:
            raise ConnectionLost("Client closed", final=True)
        if self._connected.is_set():
            return
        wait = None
        if self._connect_wait_s is not None:
            now = asyncio.get_running_loop().time()
            if self._give_up_at is None:
                self._give_up_at = now + self._connect_wait_s
            wait = max(0.0, self._give_up_at - now)
        connected = asyncio.ensure_future(self._connected.wait())
        closed = asyncio.ensure_future(self._closed_event.wait())
        try:
            done, _ = await asyncio.wait({connected, closed}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
        finally:
            connected.cancel()
            closed.cancel()
        if self._closed:
            raise ConnectionLost("Client closed", final=True)
        if not done:
            raise ConnectionLost(
                f"The connection to the workspace did not come back in {self._connect_wait_s:g} s: "
                "the request was not sent"
            )

    async def _send_raw(
        self,
        msg: Request,
        *,
        before_send: Callable[[aiohttp.ClientWebSocketResponse], None] | None = None,
    ) -> None:
        """Send *msg*; *before_send* gets the connection in the same synchronous segment as the write, and may refuse
        the send.
        """
        await self._wait_until_connected()
        ws = self._ws
        if ws is None or ws.closed:
            raise ConnectionLost("Not connected to the workspace: the request was not sent")
        from primer.workspace.runtime.protocol import serialize

        frame = serialize(msg)
        # The runtime drops the whole connection on a frame past its limit, the same as ours: fail this request alone.
        # The frame is ASCII JSON, so its length is its size in bytes.
        if len(frame) > _MAX_WS_MSG_SIZE:
            raise RuntimeError(
                ErrorCode.EPROTOCOL,
                f"{msg.op} request is {len(frame)} bytes; the runtime accepts at most {_MAX_WS_MSG_SIZE}",
            )
        if before_send is not None:
            before_send(ws)
        try:
            await ws.send_str(frame)
        except ConnectionError as exc:
            raise ConnectionLost("Connection lost: the connection to the workspace dropped while the request was being sent") from exc

    def _runtime_has(self, minimum: tuple[int, int]) -> bool:
        """Whether the SERVER reported at least *minimum*, compared as numbers ("1.10" > "1.4"); "0.0" or garbage is
        no.
        """
        try:
            major, minor = (int(part) for part in self._negotiated_version.split(".")[:2])
        except ValueError:
            return False
        return (major, minor) >= minimum

    def _cancel_exec_in_background(self, req_id: int, sent_on: aiohttp.ClientWebSocketResponse) -> None:
        """Tell the runtime to stop an exec without awaiting the send (a stalled socket must not hold up a cancel).

        Only on protocol 1.4 or later, and only on the connection the exec went out on.
        """
        ws = self._ws
        if self._closed or ws is None or ws is not sent_on or ws.closed or not self._runtime_has((1, 4)):
            return
        task = asyncio.get_running_loop().create_task(self._send_exec_cancel(req_id, ws), name=f"exec-cancel:{req_id}")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _send_exec_cancel(self, target_req_id: int, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Send one ``exec_cancel``, best effort: a closing connection stops the command anyway."""
        from primer.workspace.runtime.protocol import serialize

        request = Request(req_id=self._alloc_req_id(), op=OpName.EXEC_CANCEL, args={"target_req_id": target_req_id})
        try:
            await ws.send_str(serialize(request))
        except Exception as exc:  # noqa: BLE001 - best effort
            logger.debug("exec_cancel for req_id=%s was not sent: %s", target_req_id, exc)


    async def _receive_loop(self) -> None:
        """Dispatch incoming WS frames to waiting futures / stream queues."""
        ws = self._ws
        assert ws is not None
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._dispatch_text(msg.data)
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    self._dispatch_binary(msg.data)
                elif msg.type == aiohttp.WSMsgType.PONG:
                    self._on_pong()
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.ERROR,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("receive_loop error: %s", exc)
        finally:
            self._on_disconnect()

    def _dispatch_text(self, text: str) -> None:
        import json

        try:
            raw = json.loads(text)
        except Exception:  # noqa: BLE001
            logger.warning("Received non-JSON frame: %.120s", text)
            return

        req_id: int = raw.get("req_id", -1)

        # Single-shot response
        if "ok" in raw:
            fut = self._pending.get(req_id)
            if fut is None and req_id in self._streams:
                # A failed streaming op is answered {"ok": false}: route it into the stream queue, or the consumer waits
                # for ever.
                self._streams[req_id].put_nowait(raw)
                return
            if fut and not fut.done():
                if raw["ok"]:
                    fut.set_result(raw.get("result") or {})
                else:
                    err = raw.get("error") or {}
                    fut.set_exception(
                        RuntimeError(
                            err.get("code", ErrorCode.EPROTOCOL),
                            err.get("message", "unknown error"),
                        )
                    )
            return

        # Streaming event (exec stdout/stderr, watch change, etc.)
        if "event" in raw:
            q = self._streams.get(req_id)
            if q is not None:
                q.put_nowait(raw)
            return

        logger.debug("Unrecognised frame for req_id=%s: %s", req_id, text[:120])

    def _dispatch_binary(self, data: bytes) -> None:
        """Binary frames (bulk payload) begin with ``(req_id: uint32_be, seq: uint16_be, total: uint16_be)``; queue them
        raw.
        """
        import struct

        if len(data) < 8:
            return
        req_id = struct.unpack_from(">I", data, 0)[0]
        q = self._streams.get(req_id)
        if q is not None:
            q.put_nowait(data[8:])


    def _on_pong(self) -> None:
        """Unused by aiohttp's client loop: liveness is the manual ping in :meth:`_heartbeat_loop` (no
        ``heartbeat=``).
        """
        self._pong_received = True

    async def _heartbeat_loop(self) -> None:
        """Send ``health`` every ``_HEARTBEAT_INTERVAL_S`` (a WS PING is accepted by a half-open connection).

        Any answer, or a moved ``last_activity`` (a big message ahead of it), counts as alive; after
        ``_HEARTBEAT_MAX_MISSED`` silent ones the connection is force-closed and the reconnect loop takes over.
        """
        missed = 0
        try:
            while not self._closed:
                await asyncio.sleep(self._HEARTBEAT_INTERVAL_S)
                ws = self._ws
                if ws is None or ws.closed:
                    break
                seen = getattr(ws, "last_activity", None)
                try:
                    await self._send_request(OpName.HEALTH, {}, timeout=self._HEALTH_TIMEOUT_S)
                    missed = 0
                    continue
                except RuntimeError as exc:
                    if not isinstance(exc.__cause__, ConnectionError):  # a ping that could not be sent is a miss
                        missed = 0  # answered (an error), or the connection dropped: the receive loop handles a drop
                        continue
                except (TimeoutError, ConnectionError, aiohttp.ClientError):
                    pass
                if getattr(ws, "last_activity", None) != seen:
                    missed = 0  # a large message is moving over a slow link; the answer waits behind it
                    continue
                missed += 1
                logger.warning(
                    "Heartbeat ping failed (%d/%d)",
                    missed,
                    self._HEARTBEAT_MAX_MISSED,
                )
                if missed >= self._HEARTBEAT_MAX_MISSED:
                    logger.error("3 missed heartbeats, forcing reconnect")
                    if ws and not ws.closed:
                        await ws.close()
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass


    def _on_disconnect(self) -> None:
        """Called when the WS closes unexpectedly."""
        self._connected.clear()
        self._disconnected.set()  # the reconnect loop is parked on it
        if not self._closed:
            logger.info("WS disconnected; reconnect loop will retry")
        self._fail_all_pending("Client closed" if self._closed else "Connection lost")
        self._close_all_streams()

    def _fail_all_pending(self, message: str) -> None:
        exc = ConnectionLost(message, final=self._closed)
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    def _close_all_streams(self) -> None:
        for q in list(self._streams.values()):
            q.put_nowait(_STREAM_CLOSED)
        self._streams.clear()

    @staticmethod
    def _is_workspace_gone(exc: BaseException) -> bool:
        """True when the workspace no longer exists (a 404 handshake, or ``dial`` raising :class:`NotFoundError`)."""
        return isinstance(exc, NotFoundError) or (
            isinstance(exc, aiohttp.WSServerHandshakeError)
            and exc.status == 404
        )

    async def _reconnect_loop(self) -> None:
        """Reconnect with back-off after each drop, for ever, except that a gone workspace (404) closes the client."""
        delays = list(self._RECONNECT_DELAYS)
        attempt = 0
        try:
            while not self._closed:
                # Event-driven: a connected client waits on the disconnect; one already down goes straight to the next
                # back-off.
                if self._connected.is_set():
                    await self._disconnected.wait()
                if self._closed:
                    return
                delay = delays[min(attempt, len(delays) - 1)]
                logger.info("Reconnect attempt %d in %.0fs", attempt + 1, delay)
                with contextlib.suppress(TimeoutError):  # the back-off, cut short when somebody asks (reconnect_now)
                    async with asyncio.timeout(delay):
                        await self._retry_now.wait()
                self._retry_now.clear()
                attempt += 1
                outcome = self._attempt or self._new_attempt()
                try:
                    await self._do_connect()
                    attempt = 0  # reset backoff on success
                    outcome.set_result(None)
                    self._attempt = None
                    logger.info("Reconnected successfully")
                except Exception as exc:  # noqa: BLE001
                    outcome.set_exception(exc)
                    self._attempt = None
                    if self._is_workspace_gone(exc) and (self._is_gone is None or await self._is_gone()):
                        logger.info(
                            "Workspace gone (404 on reconnect to %s); "
                            "stopping reconnect loop and evicting client",
                            self._url,
                        )
                        self._gone = True
                        # Close in a new task: aclose() cancels this one, so awaiting it here would cancel us mid-await.
                        asyncio.create_task(  # noqa: RUF006
                            self.aclose(), name="runtime-evict-gone"
                        )
                        return
                    logger.warning("Reconnect failed: %s", exc)
        finally:
            # The loop is over (closed, gone, cancelled): whoever still waits for an attempt is told so.
            if self._attempt is not None and not self._attempt.done():
                self._attempt.set_exception(RuntimeError(ErrorCode.EPROTOCOL, "Client closed"))


    async def _do_connect(self) -> None:
        """Open a new WS connection and run the hello handshake."""
        if self._dial is not None:
            self._ws = await self._dial()
        else:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            url = await self._find_url() if self._find_url is not None else self._url
            self._ws = await self._session.ws_connect(
                url, headers={"Authorization": f"Bearer {self._token}"}, max_msg_size=_MAX_WS_MSG_SIZE
            )

        try:
            server_result = await self._hello()
        except BaseException:
            # Nothing else closes it: the next connect only replaces it, and on a machine's link a socket left open holds
            # a relay and a runner stream.
            with contextlib.suppress(Exception):
                await self._ws.close()
            raise

        # Capture the server's reported protocol version so callers can gate
        # on capability (e.g. state_commit requires runtime >= 1.1).
        server_proto = server_result.get("protocol", "")
        if server_proto:
            self._negotiated_version = server_proto
        # And the workspace root it named: ``None`` keeps the
        # "unknown" state when the key is absent, an empty string is not a root.
        root = server_result.get("workspace_root")
        self._hello_workspace_root = root if isinstance(root, str) and root else None

        # asyncio.wait waits for the cancelled task without raising, so a cancel aimed at THIS task is not swallowed.
        for task in (self._receive_task, self._heartbeat_task):
            if task and not task.done():
                task.cancel()
                await asyncio.wait({task})
                if not task.cancelled():
                    task.exception()  # retrieved: nobody else reads what the old task ended with

        if self._closed:
            # ``aclose`` ran while the old tasks unwound without cancelling this caller (``connect`` is not the reconnect task):
            # do not start tasks or report a connection on a closed client.
            if not self._ws.closed:
                await self._ws.close()
            raise RuntimeError(ErrorCode.EPROTOCOL, "Client closed")

        self._receive_task = asyncio.create_task(
            self._receive_loop(), name="runtime-receive"
        )
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name="runtime-heartbeat"
        )
        self._disconnected.clear()  # the connection is up: the reconnect loop parks again on the next drop
        self._give_up_at = None  # and the next outage is waited for again
        self._connected.set()

    async def _hello(self) -> dict[str, Any]:
        """The hello handshake over ``self._ws``: the runtime's answer."""
        hello = Request(
            req_id=0,
            op=OpName.HELLO,
            args={
                "protocol": self._protocol_version,
                "client": "primer-worker/0.1.0",
            },
        )
        from primer.workspace.runtime.protocol import serialize

        await self._ws.send_str(serialize(hello))

        resp_msg = await asyncio.wait_for(self._ws.receive(), timeout=10.0)
        if resp_msg.type != aiohttp.WSMsgType.TEXT:
            raise RuntimeError(
                ErrorCode.EPROTOCOL,
                f"Expected TEXT for hello response, got {resp_msg.type}",
            )

        import json

        resp = json.loads(resp_msg.data)
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise RuntimeError(
                err.get("code", ErrorCode.EPROTOCOL),
                err.get("message", "hello failed"),
            )
        return resp.get("result") or {}


    async def _iter_stream(
        self,
        req_id: int,
        q: asyncio.Queue[Any],
        *,
        abort: asyncio.Event | None = None,
    ) -> AsyncIterator[Any]:
        """Items of *q* until it closes or *abort* fires, sleeping on both together."""
        while True:
            if abort is not None and abort.is_set():
                break
            if abort is None:
                item = await q.get()
            else:
                get = asyncio.ensure_future(q.get())
                aborted = asyncio.ensure_future(abort.wait())
                try:
                    await asyncio.wait({get, aborted}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    aborted.cancel()
                    if not get.done():
                        get.cancel()    # a get cancelled before it took an item leaves the item in the queue
                if not get.done():
                    break               # the abort fired first
                item = get.result()
            if item is _STREAM_CLOSED:
                break
            yield item


class RuntimePtyHandle:
    """A live PTY proxied from the runtime: ``events`` streams it; ``stdin``, ``resize`` and ``close`` are requests."""

    def __init__(
        self,
        client: "RuntimeClient",
        req_id: int,
        queue: "asyncio.Queue[Any]",
    ) -> None:
        self._client = client
        self._req_id = req_id
        self._queue = queue

    async def events(self) -> AsyncIterator[PtyOutput]:
        """Yield data frames, then one exit frame; ``RuntimeError`` when the runtime refused ``pty_open``."""
        try:
            async for item in self._client._iter_stream(self._req_id, self._queue):
                if not isinstance(item, dict):
                    continue
                if "ok" in item and not item["ok"]:
                    err = item.get("error") or {}
                    raise RuntimeError(
                        err.get("code", ErrorCode.EPROTOCOL),
                        err.get("message", "pty_open failed"),
                    )
                event = item.get("event")
                # Payload under the envelope's "data" (top level as a fallback).
                payload = item.get("data") if isinstance(item.get("data"), dict) else item
                if event == "pty_open":
                    continue
                if event == "data":
                    yield PtyOutput(
                        kind="data",
                        data=base64.b64decode(payload.get("data_b64", "") or ""),
                    )
                elif event == "exit":
                    yield PtyOutput(kind="exit", code=int(payload.get("code", -1)))
                    return
        finally:
            self._client._streams.pop(self._req_id, None)

    async def stdin(self, data: bytes) -> None:
        """Send *data* to the pty (browser stdin → runtime pty master)."""
        await self._client._send_request(
            OpName.PTY_STDIN,
            {"target_req_id": self._req_id, "data_b64": base64.b64encode(data).decode()},
        )

    async def resize(self, cols: int, rows: int) -> None:
        """Change the runtime pty's window size."""
        await self._client._send_request(
            OpName.PTY_RESIZE,
            {"target_req_id": self._req_id, "cols": cols, "rows": rows},
        )

    async def close(self) -> None:
        """Terminate the runtime pty and drop the stream (best-effort)."""
        try:
            await self._client._send_request(
                OpName.PTY_CLOSE, {"target_req_id": self._req_id},
            )
        except RuntimeError:
            # Connection already gone / pty already reaped — nothing to do.
            pass
        finally:
            self._client._streams.pop(self._req_id, None)


class RuntimeBrowserLink:
    """The browser inside a workspace, passed on by the runtime: a :class:`~primer.workspace.browser_link.BrowserLink`.

    It ends with the connection it was opened on.
    """

    def __init__(self, client: RuntimeClient, req_id: int, queue: "asyncio.Queue[Any]") -> None:
        self._client = client
        self._req_id = req_id
        self._queue = queue

    async def command(self, action: str, *, timeout: float = 30, **args: Any) -> dict[str, Any]:
        lost = "The connection to the browser was lost."
        if not self._client.connected:
            raise BrowserCommandError(lost)
        params = {"target_req_id": self._req_id, "action": action, "args": args, "timeout_s": timeout}
        try:
            # The runtime times the command itself; ours is for a runtime that says nothing.
            result = await self._client._send_request(OpName.BROWSER_COMMAND, params, timeout=timeout + _BROWSER_S)
        except TimeoutError as exc:
            raise BrowserCommandError(f"The browser did not answer within {timeout:g} seconds.") from exc
        except ConnectionLost as exc:
            raise BrowserCommandError(lost) from exc
        except RuntimeError as exc:
            raise BrowserCommandError(exc.message) from exc
        data = result.get("data")
        return data if isinstance(data, dict) else {}

    async def send(self, message: dict[str, Any]) -> None:
        await self._client._post(OpName.BROWSER_SEND, {"target_req_id": self._req_id, "text": json.dumps(message)})

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        async for item in self._client._iter_stream(self._req_id, self._queue):
            if not isinstance(item, dict):
                continue
            if item.get("ok") is False or item.get("event") == "closed":
                return
            if item.get("event") == "message":
                with contextlib.suppress(ValueError):
                    said = json.loads((item.get("data") or {}).get("text") or "")
                    if isinstance(said, dict):
                        yield said

    async def close(self) -> None:
        if self._client._streams.pop(self._req_id, None) is None:
            return      # closed already, or gone with its connection
        self._queue.put_nowait(_STREAM_CLOSED)
        await self._client._post(OpName.BROWSER_CLOSE, {"target_req_id": self._req_id})


__all__ = [
    "RuntimeClient",
    "ChangeEvent",
    "PtyOutput",
    "RuntimeBrowserLink",
    "RuntimePtyHandle",
    "RuntimeError",
]
