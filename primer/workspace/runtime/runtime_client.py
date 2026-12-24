"""Worker-side WebSocket client for the workspace runtime.

Opens a persistent WS connection to the in-container runtime server,
multiplexes concurrent requests via *req_id* correlation, handles
streaming ops (exec / watch / archive), and provides automatic reconnect
with exponential back-off and a 15-second heartbeat.

Usage::

    client = RuntimeClient(url="ws://127.0.0.1:32100/", token="secret")
    await client.connect()
    data = await client.read_file("/workspace/foo.txt")
    await client.aclose()
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import stat
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import aiohttp

from primer.int.sandbox import ExecResult, FileStat
from primer.model.except_ import NotFoundError, WorkspaceUnreachableError
from primer.workspace.local.tools.exec_ import (
    _HEAD_BYTES,
    _TAIL_BYTES,
    _assemble_stream,
)
from primer.workspace.runtime.protocol import PROTOCOL_VERSION, ErrorCode, OpName, Request

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChangeEvent:
    """A filesystem change notification pushed by a ``watch_start`` subscription."""

    path: str
    event: str  # "modify" | "delete" | "create"
    mtime: float | None = None
    size: int | None = None


@dataclass(frozen=True)
class PtyOutput:
    """One frame from a proxied PTY stream.

    ``kind`` is ``"data"`` (``data`` carries raw pty output bytes) or
    ``"exit"`` (``code`` carries the child return code, ``data`` is empty).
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
    """The connection dropped under a command, a download or a request, so how it ended is not known.

    Also a :class:`~primer.model.except_.WorkspaceUnreachableError`, so a caller that does not handle it gives a tool error
    or a 503 with this message, not a bare 500 or a result that reads as finished.
    """

    __str__ = Exception.__str__

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.EPROTOCOL, message)


# The requests that ask for a change: one whose answer never came may still have been carried out.
_CHANGES = frozenset({
    OpName.WRITE_FILE, OpName.WRITE_FILE_CAS, OpName.APPEND_LINE, OpName.DELETE, OpName.STATE_COMMIT, OpName.PTY_STDIN,
})


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_file_stat(raw: dict[str, Any]) -> FileStat:
    """Convert a protocol FileStat dict to the sandbox-level :class:`FileStat`."""
    is_dir: bool = bool(raw.get("is_dir", False))
    mtime_raw = raw.get("mtime", 0.0)
    if isinstance(mtime_raw, (int, float)):
        modified_at = datetime.fromtimestamp(float(mtime_raw), tz=timezone.utc)
    else:
        modified_at = datetime.now(tz=timezone.utc)
    return FileStat(
        path=raw["path"],
        kind="dir" if is_dir else "file",
        size_bytes=int(raw.get("size", 0)),
        # The runtime always sends the full st_mode. Were it missing, the stand-in carries the type bits too: a mode without them
        # reads as "not a regular file" to SandboxWorkspace.read_file, which refuses those (the review of #869, F5).
        mode=int(raw.get("mode", (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644))),
        modified_at=modified_at,
    )


# ---------------------------------------------------------------------------
# Sentinel objects used in stream queues
# ---------------------------------------------------------------------------

_STREAM_CLOSED = object()  # signals that the stream has ended normally

# Workspace files (e.g. read_file on large PDFs) are read
# over the runtime WebSocket in a single message; aiohttp's 4 MiB default cap
# drops the socket for larger docs. Allow generously-large runtime messages.
# NOTE: keep this a bounded cap (never 0/unlimited) so a runaway message
# cannot exhaust memory.
_MAX_WS_MSG_SIZE = 256 * 1024 * 1024  # 256 MiB


class _CappedStream:
    """One exec stream's retention: at most ``_HEAD_BYTES`` head +
    ``_TAIL_BYTES`` tail, the same per-stream budget the local exec tool
    keeps (the shared constants and marker come from
    ``primer.workspace.local.tools.exec_``).

    Every chunk still flows THROUGH (the stream is drained to the end, so a
    printing command never blocks on a full pipe); only the bytes RETAINED
    are bounded, which is what used to grow without bound when a ``cat`` of
    a multi-gigabyte log or a printing loop ran inside a container workspace
    (review 2026-11-23, 5.3). ``data()`` carries the ``[... N bytes omitted
    ...]`` marker exactly like the local tool's output when a middle was
    dropped, which is how the truncation is reported to the agent.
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
            # Count only the bytes actually discarded: the tail keeps its own
            # last _TAIL_BYTES, and those are NOT dropped (same counting rule
            # as the local tool's _drain).
            troom = _TAIL_BYTES - len(self._tail)
            if troom < len(chunk):
                self.dropped += len(chunk) - troom
            self._tail += chunk
            del self._tail[:-_TAIL_BYTES]

    def data(self) -> bytes:
        return _assemble_stream(bytes(self._head), bytes(self._tail), self.dropped)


# ---------------------------------------------------------------------------
# RuntimeClient
# ---------------------------------------------------------------------------


class RuntimeClient:
    """Worker-side WebSocket client that speaks the primer runtime protocol.

    Parameters
    ----------
    url:
        Full WebSocket URL of the runtime server,
        e.g. ``"ws://127.0.0.1:32100/"``.
    token:
        Bearer token injected as ``PRIMER_RUNTIME_TOKEN`` inside the container.
    protocol_version:
        Protocol major.minor to advertise during the ``hello`` handshake.
    dial:
        Opens the connection instead of ``url`` and ``token`` (a workspace on a remote machine): called before the
        first connect and before every reconnect. The socket it returns does what an aiohttp WebSocket does.
        :class:`NotFoundError` from it means the workspace is gone; any other error is tried again.
    """

    _HEARTBEAT_INTERVAL_S: float = 15.0
    _HEARTBEAT_MAX_MISSED: int = 3
    # How long a HEALTH request (``ping``, ``inspect``, the heartbeat) waits for its answer, connection included: a client
    # whose reconnects keep failing, or a runtime that went silent, must not hold the caller for ever (review W1, W22).
    _HEALTH_TIMEOUT_S: float = 10.0
    _RECONNECT_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)

    def __init__(
        self,
        *,
        url: str,
        token: str,
        protocol_version: str = PROTOCOL_VERSION,
        dial: Callable[[], Awaitable[Any]] | None = None,
        connect_wait_s: float | None = None,
    ) -> None:
        self._url = url
        self._token = token
        self._dial = dial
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
        # Set when the runtime server reports the workspace no longer exists
        # (a 404 on the WS handshake). Once gone, reconnecting can never
        # succeed, so the reconnect loop gives up and the client tears itself
        # down. Callers (e.g. a per-workspace client cache) can read
        # :attr:`gone` to evict the dead client.
        self._gone = False
        self._connected = asyncio.Event()
        # Set whenever the WS is down (a drop in ``_on_disconnect`` or an
        # ``aclose``), cleared when a connection is up (``_do_connect``). The
        # reconnect loop waits on THIS event instead of polling
        # ``_connected`` at 10 Hz while idle: zero idle wakeups, and a real
        # disconnect wakes it at once (review 2026-11-23, 5.13).
        self._disconnected = asyncio.Event()
        # Set by ``aclose``: wakes the requests waiting for a connection that can no longer come back (``_connected`` stays
        # "connected", so a closed client still reads as not connected).
        self._closed_event = asyncio.Event()
        self._lock = asyncio.Lock()
        # The reconnect loop's next or running attempt, as those who asked for one see it (``reconnect_now``), and
        # what cuts its back-off short.
        self._attempt: asyncio.Future[None] | None = None
        self._retry_now = asyncio.Event()

        # The protocol version the server confirmed during the hello
        # handshake.  Starts at "0.0" (unknown) and is updated to the
        # server-reported value once the first successful hello completes.
        self._negotiated_version: str = "0.0"
        # The workspace root the server named in its hello answer:
        # ``None`` until a hello that carries the key completes, and ``None`` for a
        # runtime that does not send it.
        self._hello_workspace_root: str | None = None

    # ------------------------------------------------------------------
    # Public lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Open the WS, run the handshake, and start background tasks.

        Idempotent — safe to call when already connected.
        """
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

    # ------------------------------------------------------------------
    # Version info
    # ------------------------------------------------------------------

    @property
    def negotiated_version(self) -> str:
        """Protocol version confirmed by the server during the hello handshake.

        Returns ``"0.0"`` until the first successful connection completes.
        The value reflects the last successful handshake; use this (not the
        advertised ``protocol_version`` constructor argument) when making
        capability checks against the connected runtime.
        """
        return self._negotiated_version

    @property
    def workspace_root(self) -> str | None:
        """The workspace root the runtime named in its hello answer.

        ``None`` until a successful hello that carries the ``workspace_root`` key
        completes, and ``None`` for a runtime that does not send it (a reader
        looks for the key; there is no protocol version bump). The value reflects
        the last successful handshake.
        """
        return self._hello_workspace_root

    @property
    def gone(self) -> bool:
        """``True`` once the runtime confirmed the workspace is destroyed.

        The reconnect loop sets this when a connect attempt is rejected with
        a 404 handshake (the backend says the workspace/pod no longer
        exists). A gone client has stopped its reconnect loop and closed
        itself; a per-workspace client cache should evict it.
        """
        return self._gone

    @property
    def connected(self) -> bool:
        """Whether a connection is up now."""
        return self._connected.is_set()

    async def reconnect_now(self) -> None:
        """Connect again now, without waiting out the back-off: returns once connected, raises what the attempt raised.

        The attempt is the reconnect loop's own, so there is never a second one beside it, and everyone who asks while
        one is due or running shares it. A caller that gives up (a timeout) leaves it running.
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

    # ------------------------------------------------------------------
    # Per-op public methods
    # ------------------------------------------------------------------

    async def ping(self) -> None:
        """Cheap liveness probe over the live WS connection.

        Sends a ``health`` request and discards the result.  Raises if
        the connection is down or the runtime responds with ``ok=false``.
        Used by :meth:`primer.workspace.runtime.ws_sandbox.WSSandbox.ping`
        and the Phase-7 workspace probe task; callers wrap the
        :class:`Exception` into a ``False`` return value. Bounded by
        ``_HEALTH_TIMEOUT_S`` (``TimeoutError`` past it).
        """
        await self._send_request(OpName.HEALTH, {}, timeout=self._HEALTH_TIMEOUT_S)

    async def read_file(
        self, path: str, *, offset: int | None = None, limit: int | None = None
    ) -> bytes:
        """The file's bytes, or from byte ``offset`` (at most ``limit`` bytes from there).

        The offset goes on the wire only to a runtime that reported protocol 1.5, and ``limit`` only to one
        that reported 1.8; an older runtime would ignore the key and return the whole file, so for it the
        whole file (from ``offset``) is read and sliced here: the same bytes either way. With a 1.8 runtime
        the frame is bounded by ``limit``, so any window of a big file can be read without a multi-gigabyte
        single frame dropping the connection (review 2026-11-23, 5.12).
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

    async def delete(self, path: str) -> None:
        await self._send_request(OpName.DELETE, {"path": path})

    async def _require_1_8(self, op: str) -> None:
        """Refuse *op* locally, as an older runtime would (EUNSUPPORTED), when the runtime reported a protocol below 1.8.

        Saves the round trip of an op the runtime would not know; the sandbox tools already fall back to their legacy
        path on EUNSUPPORTED. Waits for the connection first: the version is only known after the hello.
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
        """One recursive walk of a directory in the runtime (protocol 1.8).

        Returns ``(entries, truncated)``: each entry is ``{"path" (relative
        to the walked root), "is_dir", "size", "mtime"}``, and ``truncated``
        is true when the runtime stopped at its entry cap or its deadline.
        Replaces the one-``list_dir``-round-trip-per-directory walk the
        sandbox ``glob`` used to make (review 2026-11-23, 5.11).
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
        """One recursive regex search in the runtime (protocol 1.8).

        Returns ``{"lines", "match_count", "file_count", "truncated",
        "stop_reason", "stop_reasons", "skipped_large"}``; *lines* are shaped
        exactly like the local backend's ``grep_text`` output, with paths
        relative to the WORKSPACE root, and are bounded in the runtime by
        *head_limit* and *max_output_bytes* before they are sent. The runtime
        matches with the ``regex`` library under a per-line timeout (a
        non-compilable pattern is answered ``EPROTOCOL``).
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
        """Compare-and-swap write in the runtime (protocol 1.8).

        Returns ``True`` when the file's current bytes equaled *expected*
        (and were replaced by *content*), ``False`` when they did not (the
        file is left untouched). A missing file is an ENOENT
        :class:`RuntimeError`. Makes the sandbox ``edit`` tool's
        read-modify-write atomic (review 2026-11-23, 5.9). Only the SHA-256 of
        *expected* goes on the wire, not the whole old file.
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
        """Commit a set of file changes to the workspace state repo.

        Returns the 40-hex SHA of the new commit.
        """
        args: dict[str, Any] = {
            "files": {p: base64.b64encode(b).decode() for p, b in files.items()},
            "deletes": list(deletes),
            "message": message,
            "allow_empty": allow_empty,
        }
        result = await self._send_request(OpName.STATE_COMMIT, args)
        return result["sha"]

    async def state_read(self, paths: list[str]) -> dict[str, bytes | None]:
        """Read one or more files from the workspace state repo HEAD.

        Returns a mapping of path -> bytes (or None if the path does not exist).
        """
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
        """Return recent commits from the workspace state repo.

        Results can be filtered by session_id or agent_id (matched via git log
        --grep on the commit trailer).
        """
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
    ) -> ExecResult:
        """Run *cmd* inside the container and return the aggregated result.

        stdout and stderr are RETAINED capped, per stream at ``_HEAD_BYTES``
        head + ``_TAIL_BYTES`` tail (the local exec tool's budget; the marker
        names the omitted middle), while every chunk is still drained, so a
        multi-gigabyte log cannot be buffered into the API/worker process
        (review 2026-11-23, 5.3). A timed-out exec (the runtime kills the
        process and sends the exit event with ``timed_out: true``) raises
        :class:`TimeoutError`, as the :class:`~primer.int.sandbox.Sandbox`
        contract and every caller of :meth:`Sandbox.exec` expect
        (review 2026-11-23, 5.5). A connection that drops before the command's exit event raises :class:`ConnectionLost`;
        an ``abort`` returns what had arrived, with exit code -1.
        """
        # The runtime spawns the command via ``create_subprocess_exec(*cmd)``,
        # i.e. it expects an argv LIST. A bare string would be iterated into
        # one-character argv entries (``"pwd"`` -> ``['p','w','d']``), so wrap
        # a string command in a shell. Callers passing a list (e.g. the state
        # repo's ``["git","init"]``) are sent through unchanged.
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

        req_id = self._alloc_req_id()
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[req_id] = q

        stdout_cap = _CappedStream()
        stderr_cap = _CappedStream()
        exit_code = -1
        t_start = time.monotonic()
        # The connection the request went out on, and whether the runtime has had its say (the exit event, or a refusal of
        # the request itself): leaving the wait before that (a cancel of this task, an ``abort``, the stream closing)
        # leaves the command running in the container, holding the workspace write lock, so it is told to stop.
        sent_on: aiohttp.ClientWebSocketResponse | None = None
        finished = False

        def record_the_connection(ws: aiohttp.ClientWebSocketResponse) -> None:
            """Called by ``_send_raw`` with the socket the request is about to be written to, in the same synchronous
            segment as the write. Recorded BEFORE the send is awaited: ``send_str`` waits for the socket to drain, a cancel
            can land while it does, and by then the request is on the wire and the command may be running."""
            nonlocal sent_on
            # A disconnect while this exec waited for the connection closed every stream, this one included. Sent after
            # the reconnect, the command would run in the runtime with nobody listening (its frames are dropped) and the
            # caller would get exit code -1 with no output: fail with the connection loss, send nothing, record nothing.
            if self._streams.get(req_id) is not q:
                raise ConnectionLost("Connection lost before the command was sent; it did not run")
            sent_on = ws

        try:
            await self._send_raw(Request(req_id=req_id, op=OpName.EXEC, args=args), before_send=record_the_connection)
            async for item in self._iter_stream(req_id, q, abort=abort):
                if not isinstance(item, dict):
                    continue
                # A single-shot {"ok": false} error frame routed into the
                # stream (runtime rejected the exec request, e.g. bad argv):
                # surface it instead of waiting forever for an exit event.
                if "ok" in item and not item["ok"]:
                    finished = True
                    err = item.get("error") or {}
                    raise RuntimeError(
                        err.get("code", ErrorCode.EPROTOCOL),
                        err.get("message", "exec failed"),
                    )
                event = item.get("event")
                # The runtime serialises streaming events as the protocol
                # Event envelope: {"event": ..., "data": {...}}. The exec
                # payload (data_b64 / code) lives under the nested ``data``
                # key, NOT at the top level. Fall back to the top level so a
                # flatter future shape still works.
                payload = item.get("data") if isinstance(item.get("data"), dict) else item
                if event == "stdout":
                    stdout_cap.add(base64.b64decode(payload.get("data_b64", "")))
                elif event == "stderr":
                    stderr_cap.add(base64.b64decode(payload.get("data_b64", "")))
                elif event == "exit":
                    finished = True
                    exit_code = int(payload.get("code", -1))
                    if payload.get("timed_out"):
                        # The runtime already killed the process group: raise
                        # the TimeoutError the Sandbox contract promises
                        # (every caller of Sandbox.exec catches it) instead of
                        # returning a silent rc=-1 (review 2026-11-23, 5.5).
                        # ``finished`` is True, so the finally does not send a
                        # spurious exec_cancel for a process that is dead.
                        raise TimeoutError(
                            "exec timed out"
                            + (
                                f" after {timeout_s:g}s"
                                if timeout_s is not None
                                else " at the runtime's default timeout"
                            )
                        )
                    break
        finally:
            self._streams.pop(req_id, None)
            if sent_on is not None and not finished:
                self._cancel_exec_in_background(req_id, sent_on)

        if not finished and not (abort is not None and abort.is_set()):
            raise ConnectionLost(
                "Connection lost: the connection to the workspace dropped before the command finished;"
                " it may have run, or may still be running"
            )
        duration = time.monotonic() - t_start
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout_cap.data().decode(errors="replace"),
            stderr=stderr_cap.data().decode(errors="replace"),
            duration_seconds=duration,
        )

    async def watch(
        self,
        paths: list[str],
        events: list[str],
    ) -> AsyncIterator[ChangeEvent]:  # type: ignore[override]
        """Subscribe to filesystem change events.

        Yields :class:`ChangeEvent` objects until the caller closes the
        iterator or the connection drops.
        """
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
                    # Change details live under the Event envelope's nested
                    # ``data`` key (same shape as exec events); fall back to
                    # the top level for a flatter future shape.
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
        """Subscribe to workspace lifecycle events (EVENTS_SUBSCRIBE).

        Yields normalized dicts until the caller closes the iterator or
        the connection drops:

        * ``{"kind": "file_changed", "path": ..., "mtime": ..., "size": ...}``
          (the runtime serves these through its watch machinery, so the
          wire frames are ``watch_open`` / ``change`` / ``watch_closed``);
        * ``{"kind": "exec_started" | "exec_exited", ...}`` from
          ``ws_event`` frames.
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
        """Open an interactive PTY on the runtime and return a live handle.

        Sends ``pty_open`` (a long-lived streaming op consumed via the
        existing ``_streams`` queue) and returns a :class:`RuntimePtyHandle`
        whose :meth:`~RuntimePtyHandle.events` iterator yields output/exit
        frames; ``stdin`` / ``resize`` / ``close`` are sent as ordinary
        single-shot requests referencing the open op's ``req_id``.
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
            self._streams.pop(req_id, None)     # nobody will read this stream: the open never went out (review W55k)
            raise
        return RuntimePtyHandle(self, req_id, q)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _alloc_req_id(self) -> int:
        rid = self._next_req_id
        self._next_req_id += 1
        return rid

    async def _send_request(self, op: OpName, args: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        """Send a single-shot request and wait for the response.

        Raises :class:`RuntimeError` if the server responds with ok=false.
        Raises :class:`ConnectionLost` if the connection drops while the
        request is in-flight. With *timeout*, raises ``TimeoutError`` when the
        answer (the wait for a connection included) takes longer.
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
                    raise ConnectionLost(f"{lost}: the {op.value} request got no answer{may}") from lost
        finally:
            self._pending.pop(req_id, None)
            if fut.done() and not fut.cancelled():
                # When the send itself failed, the future may already hold the error a lost connection or an ``aclose``
                # gave every pending request; nobody awaits it any more, so mark it retrieved (no "never retrieved" log).
                fut.exception()

    async def _wait_until_connected(self) -> None:
        """Wait for the connection, or fail if the client is closed (``aclose``, or ``gone``: the reconnect loop gave up
        and closed it), which will never get one back. A client that is merely disconnected waits for its reconnect.

        With ``connect_wait_s``, one outage is waited for once: the first request that has to wait starts the clock, and
        once it has run out every request fails at once until the client is connected again. The request is not sent."""
        if self._closed:
            raise ConnectionLost("Client closed")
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
            raise ConnectionLost("Client closed")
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
        """Serialize *msg* and send it over the active WebSocket.

        *before_send*, when given, is called with the connection the message is about to be written to, in the same
        synchronous segment as the write (after the connection wait and the liveness check, nothing suspends in
        between), so what it records is the connection the message really goes out on. It may raise to refuse the send.
        """
        await self._wait_until_connected()
        ws = self._ws
        if ws is None or ws.closed:
            raise ConnectionLost("Not connected to the workspace: the request was not sent")
        from primer.workspace.runtime.protocol import serialize

        frame = serialize(msg)
        # The runtime drops the whole connection on a frame past its limit, the same as ours (GI-4): fail this request
        # alone. The frame is ASCII JSON, so its length is its size in bytes.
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
        """Whether the runtime reported a protocol of at least *minimum* (major, minor) in its hello.

        Compared as numbers ("1.10" is above "1.4") and read from what the SERVER reported, never from the version this
        client advertised: an older runtime answers an op it does not know with EUNSUPPORTED. ``"0.0"`` (never connected)
        and anything that is not ``major.minor`` count as "no".
        """
        try:
            major, minor = (int(part) for part in self._negotiated_version.split(".")[:2])
        except ValueError:
            return False
        return (major, minor) >= minimum

    def _cancel_exec_in_background(self, req_id: int, sent_on: aiohttp.ClientWebSocketResponse) -> None:
        """Tell the runtime to stop the exec requested as *req_id*, without making the caller wait for the send.

        Called from the ``finally`` of an ``exec`` that is being left early, usually by a cancel: that task must not await
        a send (a second cancel would interrupt it, and a socket that has stalled would hold the cancel up), so a separate
        task sends it, held in ``_background_tasks``. Not sent to a runtime that did not report protocol 1.4 (the command
        then runs on until its own timeout or until the connection closes, as before), and not on any connection but the
        one the exec went out on: after a reconnect that exec is gone with its connection, and req_ids mean nothing to the
        new one.
        """
        ws = self._ws
        if self._closed or ws is None or ws is not sent_on or ws.closed or not self._runtime_has((1, 4)):
            return
        task = asyncio.get_running_loop().create_task(self._send_exec_cancel(req_id, ws), name=f"exec-cancel:{req_id}")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _send_exec_cancel(self, target_req_id: int, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Send one ``exec_cancel``; best effort. The runtime's answer is not awaited (a frame for a req_id nobody waits on
        is dropped by the receive loop), and a failed send is not an error: the runtime stops the command when the
        connection closes anyway."""
        from primer.workspace.runtime.protocol import serialize

        request = Request(req_id=self._alloc_req_id(), op=OpName.EXEC_CANCEL, args={"target_req_id": target_req_id})
        try:
            await ws.send_str(serialize(request))
        except Exception as exc:  # noqa: BLE001 - best effort
            logger.debug("exec_cancel for req_id=%s was not sent: %s", target_req_id, exc)

    # ------------------------------------------------------------------
    # Receive loop
    # ------------------------------------------------------------------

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
                # An error frame for a STREAMING op (exec/watch/archive): the
                # runtime answers a failed streaming request with a single-shot
                # {"ok": false} instead of an event stream. Route it into the
                # stream queue so the consumer surfaces the error instead of
                # blocking forever waiting for an exit/close event.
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
        """Route a binary frame.

        Binary frames carry bulk payload (e.g. archive chunks).  The first
        8 bytes encode ``(req_id: uint32_be, seq: uint16_be, total: uint16_be)``
        per the protocol spec.  For simplicity we pass the raw bytes to the
        matching stream queue so :meth:`archive` can yield them.
        """
        import struct

        if len(data) < 8:
            return
        req_id = struct.unpack_from(">I", data, 0)[0]
        q = self._streams.get(req_id)
        if q is not None:
            q.put_nowait(data[8:])

    # ------------------------------------------------------------------
    # Heartbeat
    # ------------------------------------------------------------------

    def _on_pong(self) -> None:
        """Called when a PONG frame is received from the server.

        Note: aiohttp's client-side ``async for`` loop does not surface PONG
        frames directly.  Liveness detection is instead implemented via the
        manual ping loop in :meth:`_heartbeat_loop`, which closes the WS after
        ``_HEARTBEAT_MAX_MISSED`` cycles without a successful response.
        aiohttp's own ``heartbeat`` kwarg on ``ws_connect`` is *not* used here
        so that our explicit ping/pong counting remains the single authority.
        """
        self._pong_received = True

    async def _heartbeat_loop(self) -> None:
        """Check the runtime answers, every ``_HEARTBEAT_INTERVAL_S`` seconds.

        Sends a ``health`` request (it travels the normal response path, so
        an answer proves the runtime is there; a WS PING only proves the
        frame was written, which a half-open connection accepts, review W22)
        and waits ``_HEALTH_TIMEOUT_S`` for the answer. Any answer, an error
        one included, counts as alive, and so does a socket whose
        ``last_activity`` moved meanwhile (a machine link: the answer waits
        behind a large message). After ``_HEARTBEAT_MAX_MISSED``
        consecutive unanswered ones the connection is force-closed and the
        reconnect loop takes over.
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

    # ------------------------------------------------------------------
    # Reconnect
    # ------------------------------------------------------------------

    def _on_disconnect(self) -> None:
        """Called when the WS closes unexpectedly."""
        self._connected.clear()
        self._disconnected.set()  # the reconnect loop is parked on it (review 2026-11-23, 5.13)
        if not self._closed:
            logger.info("WS disconnected; reconnect loop will retry")
        self._fail_all_pending("Client closed" if self._closed else "Connection lost")
        self._close_all_streams()

    def _fail_all_pending(self, message: str) -> None:
        exc = ConnectionLost(message)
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
        """True if *exc* means the workspace/runtime no longer exists.

        A WS handshake rejected with HTTP 404 is unambiguous: the backend
        (or the gateway routing to its pod) reports the workspace endpoint
        is gone. Reconnecting can never succeed in that case, so the
        reconnect loop must give up rather than retry forever. A ``dial``
        says the same with :class:`NotFoundError`.
        """
        return isinstance(exc, NotFoundError) or (
            isinstance(exc, aiohttp.WSServerHandshakeError)
            and exc.status == 404
        )

    async def _reconnect_loop(self) -> None:
        """Reconnect with exponential back-off whenever the WS closes.

        Retries transient failures forever, but gives up permanently if the
        runtime reports the workspace is gone (a 404 handshake): the loop
        marks the client closed/gone and tears down so it can be evicted
        from any per-workspace cache instead of spinning forever.
        """
        delays = list(self._RECONNECT_DELAYS)
        attempt = 0
        try:
            while not self._closed:
                # Wait for a disconnect signal. Event-driven (review 2026-11-23, 5.13): a
                # connected client waits on ``_disconnected`` with ZERO idle wakeups (it
                # used to poll ``_connected`` every 0.1 s), and a real drop wakes the
                # wait at once, so reconnection is never delayed by the poll. A client
                # that is ALREADY down (a failed reconnect attempt) skips the wait and
                # straight to the next backoff, exactly as the old loop did.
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
                    if self._is_workspace_gone(exc):
                        logger.info(
                            "Workspace gone (404 on reconnect to %s); "
                            "stopping reconnect loop and evicting client",
                            self._url,
                        )
                        self._gone = True
                        # Tear ourselves down so the cache can drop us and the
                        # session/streams release. Spawn it as a task: aclose()
                        # cancels this very task, so awaiting it here would
                        # cancel us mid-await.
                        asyncio.create_task(  # noqa: RUF006
                            self.aclose(), name="runtime-evict-gone"
                        )
                        return
                    logger.warning("Reconnect failed: %s", exc)
        finally:
            # The loop is over (closed, gone, cancelled): whoever still waits for an attempt is told so.
            if self._attempt is not None and not self._attempt.done():
                self._attempt.set_exception(RuntimeError(ErrorCode.EPROTOCOL, "Client closed"))

    # ------------------------------------------------------------------
    # Core connect / handshake
    # ------------------------------------------------------------------

    async def _do_connect(self) -> None:
        """Open a new WS connection and run the hello handshake."""
        if self._dial is not None:
            self._ws = await self._dial()
        else:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            self._ws = await self._session.ws_connect(
                self._url, headers={"Authorization": f"Bearer {self._token}"}, max_msg_size=_MAX_WS_MSG_SIZE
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

        # Cancel old background tasks before spawning new ones. ``asyncio.wait`` waits for the cancelled task without raising what
        # it ended with, so a cancel aimed at THIS task (``aclose`` sends one to the reconnect task) is not mistaken for the old
        # task's own CancelledError and swallowed, as ``except (CancelledError, Exception)`` around ``await task`` did.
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

    # ------------------------------------------------------------------
    # Stream iteration helper
    # ------------------------------------------------------------------

    async def _iter_stream(
        self,
        req_id: int,
        q: asyncio.Queue[Any],
        *,
        abort: asyncio.Event | None = None,
    ) -> AsyncIterator[Any]:
        """Yield items from *q* until _STREAM_CLOSED or *abort* fires.

        Waits on the queue and the abort together, so an idle stream sleeps until one of them moves (review W55j).
        """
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
    """A live proxied PTY on the runtime (spec §6.5 container terminals).

    Returned by :meth:`RuntimeClient.open_pty`.  The API terminal endpoint
    forwards browser frames through this handle: browser stdin →
    :meth:`stdin`, resize control → :meth:`resize`, and the runtime's pty
    output/exit stream → :meth:`events` → the browser.  Follows the client's
    existing idioms — the open op is consumed via the shared ``_streams``
    queue, and the control ops are single-shot requests referencing the open
    op's ``req_id``.
    """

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
        """Yield :class:`PtyOutput` frames until the child exits.

        Emits ``kind="data"`` for each output chunk and a final
        ``kind="exit"`` frame, then returns.  Raises :class:`RuntimeError`
        if the runtime rejected the ``pty_open`` (surfaced as an ``ok=false``
        frame routed into the stream queue).
        """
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
                # Streaming events wrap their payload under the Event
                # envelope's nested ``data`` key (same shape as exec/watch);
                # fall back to the top level for a flatter future shape.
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


__all__ = [
    "RuntimeClient",
    "ChangeEvent",
    "PtyOutput",
    "RuntimePtyHandle",
    "RuntimeError",
]
