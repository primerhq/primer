"""aiohttp WebSocket server for the workspace runtime.

Entry point: ``python -m primer_runtime.server``

Environment variables:
    PRIMER_RUNTIME_TOKEN  — required shared secret; auth every WS connection.
    WORKSPACE_ROOT        — path to write ``.runtime.ready``; default ``/workspace``.
    RUNTIME_HOST          — bind host; default ``0.0.0.0``.
    RUNTIME_PORT          — bind port; default ``5959``.
    PRIMER_RUNTIME_PARENT_PIPE  set to ``1`` by a program that starts the runtime and holds its standard input: the
                          token arrives as the first line there (never in the environment), and when standard input
                          ends the process stops as on SIGTERM. Stopping in this mode also ends what finished
                          commands left running. Unset (the default), standard input is never read.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import logging
import os
import pathlib
import re
import tempfile
import threading

from aiohttp import web
from aiohttp import WSMsgType
from aiohttp.web_runner import GracefulExit

from primer_runtime.browser_op import BROWSER_OPS, BrowserRegistry, handle_browser
from primer_runtime.exec import ExecRegistry, start_exec
from primer_runtime.locks import WorkspaceLockTable
from primer_runtime.process_group import keep_command_groups, keep_forgetting_dead_groups, stop_command_groups
from primer_runtime.ops import HANDLERS, start_mutating_op, MutatingOpRegistry
from primer_runtime.events_sub import (
    EventBroadcaster,
    start_events_subscribe,
)
from primer_runtime.protocol import PROTOCOL_VERSION, ErrorCode, OpName, Response, serialize
from primer_runtime.paths import WINDOWS, to_native, to_wire
from primer_runtime.watch import WatchRegistry, cancel_watch, start_watch

if WINDOWS:
    from primer_runtime import winjob
else:  # fcntl, pty and termios do not exist on Windows: no terminal there, and the PTY ops are not implemented
    from primer_runtime.pty_op import PtyRegistry, start_pty

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Typed app keys (avoids aiohttp NotAppKeyWarning)
# ---------------------------------------------------------------------------

_KEY_TOKEN: web.AppKey[str] = web.AppKey("runtime_token", str)
_KEY_WORKSPACE_ROOT: web.AppKey[str] = web.AppKey("workspace_root", str)
_KEY_LOCKS: web.AppKey[WorkspaceLockTable] = web.AppKey("workspace_locks", WorkspaceLockTable)
_KEY_BROADCASTER: web.AppKey["EventBroadcaster"] = web.AppKey(
    "event_broadcaster", object,  # type: ignore[arg-type]
)
# Every live WebSocket of the app, so a shutdown in parent-pipe mode can close them first (see main()).
_KEY_LIVE_SOCKETS: web.AppKey[set] = web.AppKey("live_sockets", set)


# ---------------------------------------------------------------------------
# Version constants
# ---------------------------------------------------------------------------

RUNTIME_VERSION: str = "1.0.0"

_PROTOCOL_MAJOR: int = int(PROTOCOL_VERSION.split(".")[0])

# Largest inbound frame. aiohttp's 4 MiB default dropped the connection, and every terminal, exec and watch on it,
# for any file over about 3 MiB. The platform's RuntimeClient accepts the same (``_MAX_WS_MSG_SIZE``) and refuses to send
# more, so a too-big request fails alone; this covers its 128 MiB workspace-file PUT (a ~96 MiB file, base64).
_MAX_MSG_SIZE: int = 256 * 1024 * 1024

# Server-side ping: a peer that stops answering (a lost node) is dropped after this plus half again, and the
# teardown frees its terminals and watches. Any received frame counts as life, and the platform's own HEALTH heartbeat
# (every 15 s) keeps a healthy connection from ever being pinged.
_HEARTBEAT_S: float = 30.0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _check_token(expected: str, provided: str | None) -> bool:
    """Compare bearer tokens via hmac.compare_digest to prevent timing attacks."""
    if provided is None:
        return False
    return hmac.compare_digest(expected.encode(), provided.encode())


def _extract_bearer(request: web.Request) -> str | None:
    """Extract the token from ``Authorization: Bearer <token>``."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):]
    return None


def _write_ready_marker(workspace_root: str) -> None:
    """Atomically write /workspace/.runtime.ready via tmpfile + rename."""
    root = pathlib.Path(workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    ready = root / ".runtime.ready"
    # Use tmp file in same directory for atomic rename
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".runtime.ready.")
    try:
        os.close(fd)
        os.replace(tmp, ready)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    log.info("Ready marker written: %s", ready)


# ---------------------------------------------------------------------------
# WS handler
# ---------------------------------------------------------------------------


async def _ws_handler(request: web.Request) -> web.WebSocketResponse:
    """Upgrade to WebSocket, authenticate, then handle protocol ops."""
    token: str = request.app[_KEY_TOKEN]
    provided = _extract_bearer(request)
    if not _check_token(token, provided):
        raise web.HTTPUnauthorized(reason="Invalid or missing bearer token")

    ws = web.WebSocketResponse(max_msg_size=_MAX_MSG_SIZE, heartbeat=_HEARTBEAT_S)
    await ws.prepare(request)

    # --- Handshake: first message must be op="hello" ----------------------
    msg = await ws.receive()
    if msg.type != WSMsgType.TEXT:
        await ws.close(code=4400, message=b"expected_text_frame")
        return ws

    try:
        data = msg.json()
    except Exception:
        await ws.close(code=4400, message=b"invalid_json")
        return ws

    op = data.get("op")
    if op != OpName.HELLO:
        await ws.close(code=4400, message=b"expected_hello")
        return ws

    args = data.get("args") or {}
    client_protocol: str = args.get("protocol", "")
    try:
        client_major = int(client_protocol.split(".")[0])
    except (ValueError, IndexError):
        await ws.close(code=4400, message=b"invalid_protocol_version")
        return ws

    if client_major != _PROTOCOL_MAJOR:
        await ws.close(code=4400, message=b"protocol_major_mismatch")
        return ws

    # Handshake OK. The hello names the app's workspace root, in the form every path is sent in, so that a client need
    # not be told it a second time. No protocol version bump: a reader looks for the key when it wants it.
    req_id = data.get("req_id", 0)
    hello_resp = Response(
        req_id=req_id,
        ok=True,
        result={
            "protocol": PROTOCOL_VERSION,
            "runtime": RUNTIME_VERSION,
            "workspace_root": to_wire(request.app[_KEY_WORKSPACE_ROOT]),
        },
    )
    await ws.send_str(serialize(hello_resp))

    # --- Post-handshake message loop -----------------------------------------
    workspace_root: str = request.app[_KEY_WORKSPACE_ROOT]
    locks: WorkspaceLockTable = request.app[_KEY_LOCKS]
    broadcaster: EventBroadcaster = request.app[_KEY_BROADCASTER]
    # Handles for this connection's EVENTS_SUBSCRIBE broadcast
    # registrations; released at teardown below.
    events_handles: list[int] = []

    # Per-connection watch registry — tracks active subscription tasks.
    watch_registry = WatchRegistry()
    # Per-connection PTY registry — tracks live interactive terminal sessions.
    pty_registry = None if WINDOWS else PtyRegistry()
    # Per-connection exec registry — tracks in-flight streaming exec tasks so
    # a long exec never blocks the message loop below.
    exec_registry = ExecRegistry()
    # Per-connection single-shot-op registry - tracks every in-flight file and
    # state op task so none of them (a writer parked on a busy lock, a long git
    # op, a big read) blocks the message loop below.
    op_registry = MutatingOpRegistry()
    # Per-connection browser registry: the streams this connection watches and its browser requests.
    browser_registry = BrowserRegistry()

    # The teardown runs however the loop ends: a reply that cannot be sent because the client left, or any
    # other raise, would otherwise leave this connection's shells, execs and watches running for ever.
    live_sockets: set = request.app[_KEY_LIVE_SOCKETS]
    live_sockets.add(ws)  # only a connection that got this far: the ``finally`` below takes it out again
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    frame = msg.json()
                except Exception:
                    continue  # ignore malformed frames
                if not isinstance(frame, dict):
                    continue  # not a request object: malformed too

                frame_req_id = frame.get("req_id", 0)
                op_name: str = frame.get("op", "")
                args: dict = frame.get("args") or {}
                if not isinstance(args, dict):
                    await ws.send_str(serialize(Response(
                        req_id=frame_req_id, ok=False,
                        error={"code": ErrorCode.EPROTOCOL, "message": f"{op_name}: 'args' must be an object"},
                    )))
                    continue

                # --- Liveness -------------------------------------------------
                # Cheap health probe used by the platform's workspace probe task
                # and RuntimeClient.ping(). Connection-level (not a filesystem
                # op), so it is answered here rather than via the HANDLERS table.
                if op_name == OpName.HEALTH:
                    await ws.send_str(serialize(Response(
                        req_id=frame_req_id,
                        ok=True,
                        result={
                            "ok": True,
                            "version": RUNTIME_VERSION,
                            "protocol": PROTOCOL_VERSION,
                        },
                    )))
                    continue

                # --- Watch ops -----------------------------------------------
                if op_name == OpName.WATCH_START:
                    start_watch(
                        req_id=frame_req_id,
                        args=args,
                        workspace_root=workspace_root,
                        send=ws.send_str,
                        registry=watch_registry,
                    )
                    continue

                if op_name == OpName.WATCH_CANCEL:
                    target_req_id: int = (args or {}).get("target_req_id", -1)
                    cancel_watch(target_req_id, watch_registry)
                    # watch_closed is emitted by the subscription task itself
                    continue

                # --- Workspace lifecycle broadcast ---------------------------
                if op_name == OpName.EVENTS_SUBSCRIBE:
                    handle = await start_events_subscribe(
                        req_id=frame_req_id,
                        args=args,
                        workspace_root=workspace_root,
                        send=ws.send_str,
                        broadcaster=broadcaster,
                        watch_registry=watch_registry,
                    )
                    if handle is not None:
                        events_handles.append(handle)
                    continue

                # --- Interactive PTY ops --------------------------------------
                # PTY_OPEN is a long-lived streaming op (emits pty_open/data/exit
                # keyed by its req_id); the others are single-shot control
                # requests carrying target_req_id (mirrors WATCH_START/CANCEL).
                if op_name == OpName.PTY_OPEN and pty_registry is not None:
                    start_pty(
                        req_id=frame_req_id,
                        args=args,
                        workspace_root=workspace_root,
                        send=ws.send_str,
                        registry=pty_registry,
                    )
                    continue

                if op_name in (OpName.PTY_STDIN, OpName.PTY_RESIZE, OpName.PTY_CLOSE) and pty_registry is not None:
                    # Fully wrapped: these args come from client frames, and ANY
                    # exception escaping here (e.g. int("abc") → ValueError;
                    # struct.error pre-clamp) would break out of the message
                    # loop, skipping the post-loop cancel_all() teardown and
                    # leaking every PTY/watch on this connection.
                    try:
                        pty_target: int = args.get("target_req_id", -1)
                        found = True
                        if op_name == OpName.PTY_STDIN:
                            try:
                                data = base64.b64decode(args.get("data_b64", "") or "")
                            except Exception:  # noqa: BLE001
                                await ws.send_str(serialize(Response(
                                    req_id=frame_req_id, ok=False,
                                    error={"code": ErrorCode.EPROTOCOL, "message": "pty_stdin: invalid base64"},
                                )))
                                continue
                            found = pty_registry.write_stdin(pty_target, data)
                        elif op_name == OpName.PTY_RESIZE:
                            found = pty_registry.resize(
                                pty_target,
                                int(args.get("cols") or 80),
                                int(args.get("rows") or 24),
                            )
                        else:  # PTY_CLOSE
                            found = pty_registry.close(pty_target)
                    except Exception as exc:  # noqa: BLE001 - protocol boundary
                        await ws.send_str(serialize(Response(
                            req_id=frame_req_id, ok=False,
                            error={"code": ErrorCode.EPROTOCOL, "message": f"{op_name}: {exc}"},
                        )))
                        continue
                    if found:
                        await ws.send_str(serialize(Response(req_id=frame_req_id, ok=True, result={"ok": True})))
                    else:
                        await ws.send_str(serialize(Response(
                            req_id=frame_req_id, ok=False,
                            error={"code": ErrorCode.ENOENT, "message": f"no PTY for target_req_id={pty_target}"},
                        )))
                    continue

                if op_name in BROWSER_OPS:
                    await handle_browser(op_name, frame_req_id, args, ws.send_str, browser_registry)
                    continue

                # --- Streaming exec op ----------------------------------------
                # Spawn the exec stream as a tracked task (mirrors PTY_OPEN) so a
                # long-running exec does NOT block this single message loop - while
                # it streams, pty_stdin/pty_resize and file ops on this same
                # connection stay serviceable. The task owns its own framing
                # (stdout/stderr/exit events + error Response) and per-req_id output
                # ordering; cancel_all() on WS close tears it down.
                if op_name == OpName.EXEC:
                    # The registry holds ONE task per req_id: a second exec under a req_id that is still in flight would
                    # drop the first from it, out of reach of exec_cancel and of the teardown below, so it would run on
                    # holding its write lock after this socket closed. Refused before anything is spawned. (The refusal
                    # carries the refused request's req_id, which is the in-flight exec's too; RuntimeClient never reuses one.)
                    if exec_registry.in_flight(frame_req_id):
                        await ws.send_str(serialize(Response(
                            req_id=frame_req_id, ok=False,
                            error={"code": ErrorCode.EPROTOCOL, "message": f"exec: req_id {frame_req_id} is already in flight"},
                        )))
                        continue
                    start_exec(
                        req_id=frame_req_id,
                        args=args,
                        workspace_root=workspace_root,
                        locks=locks,
                        send=ws.send_str,
                        registry=exec_registry,
                        broadcaster=broadcaster,
                    )
                    continue

                # exec_cancel (protocol 1.4): a single-shot control request carrying target_req_id (mirrors PTY_CLOSE). The
                # exec's task is cancelled, which stops the command's process group and releases its write lock; one still
                # queued on the lock never starts. Guarded like the PTY control ops: the args come from a client frame, and
                # an exception escaping here would skip the teardown after the loop and leak every exec on this connection.
                if op_name == OpName.EXEC_CANCEL:
                    exec_target = args.get("target_req_id") if isinstance(args, dict) else None
                    if not isinstance(exec_target, int) or isinstance(exec_target, bool):
                        await ws.send_str(serialize(Response(
                            req_id=frame_req_id, ok=False,
                            error={"code": ErrorCode.EPROTOCOL, "message": "exec_cancel: 'target_req_id' must be an integer"},
                        )))
                    elif exec_registry.cancel(exec_target):
                        await ws.send_str(serialize(Response(req_id=frame_req_id, ok=True, result={"ok": True})))
                    else:
                        await ws.send_str(serialize(Response(
                            req_id=frame_req_id, ok=False,
                            error={"code": ErrorCode.ENOENT, "message": f"no exec for target_req_id={exec_target}"},
                        )))
                    continue

                # exec_stdin (protocol 1.10): more input for a command started with stdin_open. Guarded like the above.
                if op_name == OpName.EXEC_STDIN:
                    error = None
                    try:
                        if not exec_registry.write_stdin(args["target_req_id"], base64.b64decode(args["data_b64"])):
                            error = {"code": ErrorCode.ENOENT, "message": "no running command with an open input"}
                    except Exception as exc:  # noqa: BLE001 - protocol boundary
                        error = {"code": ErrorCode.EPROTOCOL, "message": f"exec_stdin: {exc!r}"}
                    await ws.send_str(serialize(Response(
                        req_id=frame_req_id, ok=error is None, result=None if error else {"ok": True}, error=error,
                    )))
                    continue

                # --- Single-shot ops ------------------------------------------
                handler = HANDLERS.get(op_name)
                if handler is None:
                    message = f"Op not implemented: {op_name!r}"
                    if WINDOWS and op_name == OpName.PTY_OPEN:
                        message = "Workspaces on Windows have no terminal yet"
                    err_resp = Response(
                        req_id=frame_req_id,
                        ok=False,
                        error={"code": ErrorCode.EUNSUPPORTED, "message": message},
                    )
                    await ws.send_str(serialize(err_resp))
                    continue

                # Every single-shot op runs as a tracked task (mirrors EXEC/PTY_OPEN): a writer parked on a busy lock,
                # a long git state op or a big read never blocks this loop, so HEALTH and every other frame on this
                # connection are answered meanwhile. The task owns its own single Response, keyed by
                # frame_req_id, so multiplexing is unchanged.
                start_mutating_op(
                    handler,  # type: ignore[arg-type]
                    op_name,
                    frame_req_id,
                    args,
                    workspace_root,
                    locks,
                    ws.send_str,
                    op_registry,
                )
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                break
    except ConnectionError:
        pass  # the client went away while a reply was being sent
    finally:
        live_sockets.discard(ws)
        # Cancel any lingering watch subscriptions / PTY sessions / exec streams /
        # mutating-op tasks on disconnect.
        watch_registry.cancel_all()
        if pty_registry is not None:
            pty_registry.cancel_all()
        exec_registry.cancel_all()
        op_registry.cancel_all()
        browser_registry.cancel_all()
        for handle in events_handles:
            broadcaster.unsubscribe(handle)

    return ws


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def build_app(*, token: str | None = None, workspace_root: str | None = None) -> web.Application:
    """Create and configure the aiohttp Application.

    Parameters
    ----------
    token:
        Override the ``PRIMER_RUNTIME_TOKEN`` env var (useful in tests).
    workspace_root:
        Override the ``WORKSPACE_ROOT`` env var (useful in tests).
    """
    resolved_token = token or os.environ.get("PRIMER_RUNTIME_TOKEN", "")
    if not resolved_token:
        raise RuntimeError("PRIMER_RUNTIME_TOKEN must be set (or pass token= to build_app)")

    resolved_root = workspace_root or os.environ.get("WORKSPACE_ROOT", "/workspace")
    if re.match(r"/[A-Za-z](/|$)", resolved_root):
        resolved_root = to_native(resolved_root)  # the form every other path has on the wire

    app = web.Application()
    app[_KEY_TOKEN] = resolved_token
    app[_KEY_WORKSPACE_ROOT] = resolved_root
    # One advisory write-lock table per app: shared across every WS connection
    # to this workspace so concurrent writers to the same file/scope serialize.
    app[_KEY_LOCKS] = WorkspaceLockTable()
    app[_KEY_BROADCASTER] = EventBroadcaster()
    app[_KEY_LIVE_SOCKETS] = set()

    # Write the ready marker on startup (inside the event loop).
    async def _on_startup(application: web.Application) -> None:
        _write_ready_marker(application[_KEY_WORKSPACE_ROOT])

    app.on_startup.append(_on_startup)
    app.router.add_get("/", _ws_handler)

    return app


# ---------------------------------------------------------------------------
# __main__ entry point
# ---------------------------------------------------------------------------


_PARENT_PIPE_VAR = "PRIMER_RUNTIME_PARENT_PIPE"
_TOKEN_MAX_BYTES = 4096
_TOKEN_READ_TIMEOUT_S = 10.0
_PARENT_SHUTDOWN_TIMEOUT_S = 5.0


def _parent_pipe_requested() -> bool:
    """Whether ``PRIMER_RUNTIME_PARENT_PIPE`` asks for the parent-pipe mode: only ``1`` does."""
    return os.environ.get(_PARENT_PIPE_VAR) == "1"


def _read_stdin_line(fd: int = 0) -> bytes | None:
    """Read the first line of *fd* on the calling thread. Returns the line, ``None`` on end of input.

    A daemon thread runs this before the event loop starts: an ordinary pipe cannot be awaited with asyncio
    (and cannot be waited on at all on Windows), so the thread blocks in ``os.read`` and
    the caller bounds it with a join timeout, not with a select. At most :data:`_TOKEN_MAX_BYTES` bytes; a
    parent that neither sends a line nor closes its end is refused by the caller's timeout, not by this loop.
    A line that ends with the limit and no newline is refused rather than truncated; bytes after the first
    line are left for the end-of-input watcher. *fd* is parameterised so tests can hand it a pipe.
    """
    data = b""
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:  # standard input ended before any line: the same error as a missing token.
            return None
        data += chunk
        if b"\n" in data:
            break
        # The cap leaves room for the newline of a full-length token: 4 KiB of token plus the line ending is the
        # longest line that is still "at most 4 KiB" of token.
        if len(data) > _TOKEN_MAX_BYTES + 1:
            raise RuntimeError(f"the token line on standard input exceeds {_TOKEN_MAX_BYTES} bytes")
    line = data.split(b"\n", 1)[0].rstrip(b"\r")
    if len(line) > _TOKEN_MAX_BYTES:
        raise RuntimeError(f"the token line on standard input exceeds {_TOKEN_MAX_BYTES} bytes")
    return line


def _read_parent_token(fd: int = 0) -> str:
    """Read the token as the first line of standard input, on a daemon thread.

    The token never reaches a log and never the environment of any child: it is handed to :func:`build_app`
    only, and the line that carried it is discarded once read. An EMPTY line comes back as ``""`` and
    ``build_app`` raises the same error as for a missing token; so does standard input that ended before any
    line. The thread is a daemon and finishes once the line is read, so it cannot hold the interpreter at
    exit. *fd* defaults to standard input (0) and is parameterised so tests can hand it a pipe.
    """
    result: list[bytes | None] = []
    error: list[BaseException] = []

    def read() -> None:
        try:
            result.append(_read_stdin_line(fd))
        except BaseException as exc:  # noqa: BLE001 - carried to the main thread to raise there
            error.append(exc)

    thread = threading.Thread(target=read, name="runtime-token-reader", daemon=True)
    thread.start()
    # The bound is the join, not a select in the thread: select does not work on a pipe on Windows.
    thread.join(_TOKEN_READ_TIMEOUT_S)
    if thread.is_alive():
        raise RuntimeError(
            f"no token line arrived on standard input within {_TOKEN_READ_TIMEOUT_S:g} seconds"
        )
    if error:
        raise error[0]
    line = result[0] if result else None
    if line is None:
        return ""  # standard input ended with no line: build_app raises the missing-token error.
    return line.decode("utf-8", errors="strict")


def _watch_stdin(loop: asyncio.AbstractEventLoop) -> None:
    """Stop the process as on SIGTERM when standard input ends (the parent is gone).

    A standard input that can no longer be read means the same.

    A daemon thread blocked in ``os.read(0, ...)`` for the rest of the runtime's life: it cannot be awaited
    (an ordinary pipe is not awaitable, and not on Windows) and must not run on the loop or on the main thread
    (a blocking read there can abort the interpreter at exit). When the read returns empty, that is end of
    input; the thread hands it to the loop with ``call_soon_threadsafe``, which raises the graceful exit, the
    same path SIGTERM takes. The thread is a daemon, so it never keeps the process alive by itself.
    """

    def on_end_of_input() -> None:
        raise GracefulExit()

    def watch() -> None:
        with contextlib.suppress(OSError):  # unreadable is the parent gone, like the end of input.
            while os.read(0, 4096):
                pass  # bytes after the first line are ignored; only the end of input matters.
        try:
            loop.call_soon_threadsafe(on_end_of_input)
        except RuntimeError:
            pass  # the loop is already closed: the process is going down anyway.

    threading.Thread(target=watch, name="runtime-stdin-watch", daemon=True).start()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if WINDOWS:
        # The current folder is the workspace, and Windows looks there first for a program: a git.exe put there
        # must not be what the runtime runs.
        os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    host = os.environ.get("RUNTIME_HOST", "0.0.0.0")
    port = int(os.environ.get("RUNTIME_PORT", "5959"))
    if WINDOWS:
        # Every command is started inside this job as well, so they all end when the runtime does, however it ends.
        job = winjob.Job(kill_on_close=True)
        job.add(os.getpid())
    parent_pipe = _parent_pipe_requested()
    # A primer of an earlier version sets the token under this name as well.
    os.environ.pop("RUNTIME_TOKEN", None)
    if parent_pipe:
        # Both variables go: the parent-pipe flag, and any token left in the environment so it can never reach a
        # child's environment from here on.
        os.environ.pop(_PARENT_PIPE_VAR, None)
        os.environ.pop("PRIMER_RUNTIME_TOKEN", None)
        token = _read_parent_token()
    else:
        # Take the shared secret OUT of the environment and hand it to the app only: every exec, terminal and git
        # process the runtime starts inherits os.environ, and a variable left here would let any command read the
        # secret with `env`. build_app raises the same error when the token is missing.
        # KNOWN LIMIT: on Linux a process of the same user can still read this process's startup environment
        # from /proc/<pid>/environ; the pop stops inheritance into children, not that path.
        token = os.environ.pop("PRIMER_RUNTIME_TOKEN", "")
    app = build_app(token=token)
    if parent_pipe:
        # A parent that is gone ends standard input; the runtime must stop then, and quickly: a client left
        # connected and a command still running are ended within a few seconds, not the 60 s default. The stdin
        # reader is armed on the loop run_app creates, once the site is up.
        async def _arm_stdin_on_startup(_application: web.Application) -> None:
            _watch_stdin(asyncio.get_running_loop())

        # A connection left open at shutdown would otherwise hold the stop for two shutdown_timeout waits (the
        # in-progress request, then the handler task) before aiohttp force-cancels it, and the running command
        # dies only when that cancellation reaches the handler's teardown. Closing the live sockets first lets
        # every handler end through its own teardown (which stops the command's process group) at once; the
        # server's shutdown then finds nothing left to wait for.
        async def _close_live_sockets(_application: web.Application) -> None:
            # All at once, each under its own 1 s limit: several dead clients cost one second together, not one each.
            await asyncio.gather(
                *(
                    asyncio.wait_for(live.close(), timeout=1.0)
                    for live in list(_application[_KEY_LIVE_SOCKETS])
                ),
                return_exceptions=True,
            )

        # A group that ends by itself is dropped on a timer, so that the stop does not signal a number the system has
        # since given to somebody else.
        forgetting: asyncio.Task[None] | None = None

        async def _start_forgetting(_application: web.Application) -> None:
            nonlocal forgetting
            keep_command_groups()
            forgetting = asyncio.create_task(keep_forgetting_dead_groups())

        # Then what finished commands left running: with the sockets closed, no new command can arrive.
        async def _end_command_groups(_application: web.Application) -> None:
            if forgetting is not None:
                forgetting.cancel()
            await stop_command_groups()

        app.on_startup.append(_arm_stdin_on_startup)
        app.on_startup.append(_start_forgetting)
        app.on_shutdown.append(_close_live_sockets)
        app.on_shutdown.append(_end_command_groups)
        web.run_app(app, host=host, port=port, shutdown_timeout=_PARENT_SHUTDOWN_TIMEOUT_S)
    else:
        web.run_app(app, host=host, port=port)


if __name__ == "__main__":
    main()
