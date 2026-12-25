"""Interactive PTY op handler for the workspace runtime.

Spawns a login shell (or an arbitrary command) attached to a
pseudo-terminal, streams the master-side output to the caller as
:class:`~protocol.Event` frames, and accepts stdin / window-size changes
via single-shot control requests.  This is the runtime half of the Studio
integrated terminal (spec §6.5).

Protocol
--------
Open (long-lived streaming op)::

    {"req_id": 9, "op": "pty_open",
     "args": {"cmd": ["/bin/bash", "-l"], "cols": 80, "rows": 24,
              "workdir": "sub/dir", "env": {"FOO": "bar"}}}

Outgoing (streaming)::

    {"req_id": 9, "event": "pty_open"}                         ← shell ready
    {"req_id": 9, "event": "data", "data": {"data_b64": ...}}  ← pty output
    ...
    {"req_id": 9, "event": "exit", "data": {"code": 0}}        ← child exited

Control (single-shot; reference the open op via ``target_req_id``)::

    {"req_id": 10, "op": "pty_stdin",  "args": {"target_req_id": 9, "data_b64": ...}}
    {"req_id": 11, "op": "pty_resize", "args": {"target_req_id": 9, "cols": 120, "rows": 40}}
    {"req_id": 12, "op": "pty_close",  "args": {"target_req_id": 9}}

Each control op replies with a single-shot :class:`~protocol.Response`
(``ok=True`` on success, or an ``OpError``/``ENOENT`` for an unknown
target).  This mirrors the ``watch_start`` / ``watch_cancel`` split — the
long-lived op streams events while short control requests act on it.

Spawning + reading
------------------
The PTY is created with :func:`os.openpty` and the child is launched via
``asyncio.create_subprocess_exec(stdin=stdout=stderr=slave, start_new_session=True)``.
The master fd is drained with ``loop.add_reader`` (fully non-blocking, no
executor threads) into an :class:`asyncio.Queue` that a single per-session
task forwards in order so terminal output never re-orders.  On child exit
the master read returns EOF (or ``EIO`` on Linux), the child is reaped, and
the final ``exit`` event carries its return code.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import logging
import os
import pty
import shutil
import signal
import struct
import termios
from collections.abc import Callable, Coroutine
from typing import Any

from primer_runtime.ops import OpError, _resolve_safe
from primer_runtime.process_group import forget_dead_groups, remember_group, start_to_the_end
from primer_runtime.protocol import ErrorCode, Event, serialize

log = logging.getLogger(__name__)

_READ_CHUNK = 65536

# High-water mark for the master-fd -> WebSocket output queue. Each chunk is
# up to ``_READ_CHUNK`` (64 KiB), so this caps buffered terminal output at
# ~16 MiB. A runaway child (``yes``, a chatty build) paired with a slow or
# blocked WebSocket consumer would otherwise grow the queue without bound.
# When the cap is hit we drop the OLDEST buffered chunk (see
# ``_enqueue_output``) — losing the stalest terminal output is the acceptable
# degradation.
_OUTPUT_QUEUE_MAX_CHUNKS = 256

# Cap on stdin bytes queued for a program that is not reading them (GI-3). The master fd is non-blocking, so a paste
# the pty cannot take yet waits here and the loop's writer callback drains it; a paste that would push the queue past
# the cap is refused whole. 1 MiB is far beyond any typed or pasted input and small next to the runtime's memory.
_STDIN_PENDING_MAX = 1024 * 1024


def _enqueue_output(queue: "asyncio.Queue[bytes]", data: bytes) -> bool:
    """Put *data* on the bounded output *queue*, dropping the OLDEST buffered
    chunk when the queue is already at its high-water mark.

    Returns ``True`` iff a chunk was dropped. Drop-oldest keeps memory bounded
    when a slow/blocked WebSocket consumer can't keep up with a runaway child.
    The empty EOF sentinel is never starved out: a slot is always freed before
    the re-put, so the terminating ``b""`` always lands.
    """
    try:
        queue.put_nowait(data)
        return False
    except asyncio.QueueFull:
        dropped = False
        try:
            queue.get_nowait()
            dropped = True
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            pass
        return dropped


def _default_shell() -> list[str]:
    """Return the argv for a login shell: ``$SHELL`` → bash → sh, ``-l``."""
    shell = os.environ.get("SHELL")
    if not shell:
        shell = shutil.which("bash") or "/bin/bash"
        if not os.path.exists(shell):
            shell = "/bin/sh"
    return [shell, "-l"]


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    """Apply a terminal window size to *fd* via the ``TIOCSWINSZ`` ioctl.

    Clamps to [1, 1000] (matching the API endpoint's query bounds): the
    values arrive from client control frames, and ``struct.pack("HHHH")``
    raises ``struct.error`` — NOT OSError — for values outside uint16, which
    previously escaped the resize guards and could kill the runtime
    connection's message loop.
    """
    cols = max(1, min(int(cols), 1000))
    rows = max(1, min(int(rows), 1000))
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


# ---------------------------------------------------------------------------
# Per-session state + registry
# ---------------------------------------------------------------------------


class PtySession:
    """One live PTY: the forwarding task, the master fd, and the child proc."""

    def __init__(
        self,
        req_id: int,
        master_fd: int,
        proc: asyncio.subprocess.Process,
    ) -> None:
        self.req_id = req_id
        self.master_fd = master_fd
        self.proc = proc
        self.task: asyncio.Task[None] | None = None
        self._closed = False
        self._pending = bytearray()  # stdin the pty could not take yet, drained by the loop's writer callback

    def write_stdin(self, data: bytes) -> None:
        """Write *data* to the master fd (child stdin) without ever blocking the event loop.

        The master fd is non-blocking: what the pty takes now is written (looping over short writes), and the rest
        waits in ``_pending`` for the writer callback, so input stays in order and a program that is not reading
        holds up only its own terminal (GI-3). ``OSError`` means the pty is gone (child exited between frames), so
        the write is dropped and the reader task emits ``exit`` and self-deregisters.

        Raises ``BufferError`` when the queued input would pass ``_STDIN_PENDING_MAX``; nothing of *data* is written.
        """
        if self._closed:
            return
        if len(self._pending) + len(data) > _STDIN_PENDING_MAX:
            raise BufferError(
                f"stdin refused: {len(self._pending)} bytes are already waiting for the program to read them, "
                f"and the queue holds at most {_STDIN_PENDING_MAX}"
            )
        if self._pending:
            self._pending += data  # behind what is already queued
            return
        mv = memoryview(data)
        while mv:
            try:
                written = os.write(self.master_fd, mv)
            except BlockingIOError:
                self._pending += mv
                asyncio.get_running_loop().add_writer(self.master_fd, self._drain_stdin)
                return
            except OSError:
                return
            if written <= 0:
                return
            mv = mv[written:]

    def _drain_stdin(self) -> None:
        """Writer callback: hand the pty what it takes of the queued input; stop watching once it is all written."""
        try:
            written = os.write(self.master_fd, self._pending)
        except BlockingIOError:
            return
        except OSError:
            written = len(self._pending)  # pty gone: drop the rest
        del self._pending[:written]
        if not self._pending:
            asyncio.get_running_loop().remove_writer(self.master_fd)

    def resize(self, cols: int, rows: int) -> None:
        """Change the terminal window size."""
        if self._closed:
            return
        try:
            _set_winsize(self.master_fd, cols, rows)
        except (OSError, ValueError, TypeError):
            # OSError: pty gone. ValueError/TypeError: garbage cols/rows
            # from a malformed control frame — drop, never propagate.
            pass

    def terminate(self) -> None:
        """Signal the child to exit (SIGHUP to its session group).

        The child is a session leader whose controlling terminal is the pty
        slave, so a hang-up (SIGHUP) is the semantically-correct "terminal
        closed" signal — and, unlike SIGTERM, an *interactive* shell honours
        it and exits.  The child closing the slave makes the master read
        return EOF, which drives the reader task's teardown (reap + ``exit``
        event + master close).
        """
        if self.proc.returncode is not None:
            return
        # killpg ONLY when the child is already its own process-group leader
        # (pgid == pid, i.e. its post-fork setsid completed). Before that
        # instant the child still shares OUR process group —
        # killpg(getpgid(child)) would SIGHUP this whole process (it killed
        # pytest-xdist workers intermittently when terminate() raced the
        # child's setsid).
        # os.kill, not proc.send_signal: that one collects a shell that just ended, and asyncio reports 255.
        try:
            pgid = os.getpgid(self.proc.pid)
            if pgid == self.proc.pid:
                os.killpg(pgid, signal.SIGHUP)
            else:
                os.kill(self.proc.pid, signal.SIGHUP)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(self.proc.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass


class _Opening:
    """A terminal accepted and not spawned yet: keeps what arrives for it, for ``PtyRegistry.add`` to hand over."""

    def __init__(self) -> None:
        self.stdin = bytearray()
        self.size: tuple[int, int] | None = None
        self.closed = False

    def write_stdin(self, data: bytes) -> None:
        if len(self.stdin) + len(data) > _STDIN_PENDING_MAX:
            raise BufferError(f"stdin refused: the terminal is starting and keeps at most {_STDIN_PENDING_MAX} bytes")
        self.stdin += data

    def resize(self, cols: int, rows: int) -> None:
        self.size = (cols, rows)

    def terminate(self) -> None:
        self.closed = True


class PtyRegistry:
    """Per-connection registry mapping req_id → :class:`PtySession`, from the moment ``pty_open`` is accepted."""

    def __init__(self) -> None:
        self._sessions: dict[int, PtySession] = {}
        self._opening: dict[int, _Opening] = {}

    def opening(self, req_id: int) -> None:
        self._opening[req_id] = _Opening()

    def add(self, session: PtySession) -> None:
        self._sessions[session.req_id] = session
        early = self._opening.pop(session.req_id, None)
        if early is None:
            return
        if early.size is not None:
            session.resize(*early.size)
        if early.stdin:
            session.write_stdin(bytes(early.stdin))
        if early.closed:
            session.terminate()

    def get(self, req_id: int) -> PtySession | None:
        return self._sessions.get(req_id)

    def remove(self, req_id: int) -> None:
        self._sessions.pop(req_id, None)
        self._opening.pop(req_id, None)

    def write_stdin(self, target_req_id: int, data: bytes) -> bool:
        session = self._sessions.get(target_req_id) or self._opening.get(target_req_id)
        if session is None:
            return False
        session.write_stdin(data)
        return True

    def resize(self, target_req_id: int, cols: int, rows: int) -> bool:
        session = self._sessions.get(target_req_id) or self._opening.get(target_req_id)
        if session is None:
            return False
        session.resize(cols, rows)
        return True

    def close(self, target_req_id: int) -> bool:
        session = self._sessions.get(target_req_id) or self._opening.get(target_req_id)
        if session is None:
            return False
        session.terminate()
        return True

    def cancel_all(self) -> None:
        """Terminate every live PTY (called on WS close)."""
        for session in list(self._sessions.values()):
            session.terminate()
            if session.task is not None:
                session.task.cancel()
        self._sessions.clear()


# ---------------------------------------------------------------------------
# Session coroutine
# ---------------------------------------------------------------------------


async def _run_pty(
    req_id: int,
    args: dict[str, Any],
    workspace_root: str,
    send: Callable[[str], Coroutine[Any, Any, None]],
    registry: PtyRegistry,
) -> None:
    """Task body: spawn the PTY, stream output, reap on exit.

    On a bad workdir / spawn failure a single-shot ``ok=false`` Response is
    sent (the runtime client routes it into the open op's stream queue so
    the consumer surfaces the error).  On success ``pty_open`` is emitted,
    followed by ``data`` chunks and a final ``exit`` event.
    """
    from primer_runtime.protocol import Response

    # ---- Validate + resolve args ----------------------------------------
    cmd: list[str] = args.get("cmd") or _default_shell()
    if not isinstance(cmd, list) or not cmd:
        await send(serialize(Response(
            req_id=req_id, ok=False,
            error={"code": ErrorCode.EPROTOCOL, "message": "pty_open: 'cmd' must be a non-empty list"},
        )))
        return
    try:
        cols = int(args.get("cols") or 80)
        rows = int(args.get("rows") or 24)
    except (TypeError, ValueError):  # a bad size from a client frame answers an error, never a silent dead task (GI-14)
        await send(serialize(Response(
            req_id=req_id, ok=False,
            error={"code": ErrorCode.EPROTOCOL, "message": "pty_open: 'cols' and 'rows' must be integers"},
        )))
        return
    workdir_raw: str | None = args.get("workdir")
    env_extra: dict[str, str] | None = args.get("env")

    try:
        if workdir_raw is not None:
            workdir = str(_resolve_safe(workdir_raw, workspace_root))
        else:
            workdir = workspace_root
    except OpError as exc:
        await send(serialize(Response(
            req_id=req_id, ok=False,
            error={"code": exc.code, "message": exc.message},
        )))
        return
    except Exception as exc:  # noqa: BLE001 — protocol boundary: the client
        # is waiting on this op; an uncaught exception here would leave it
        # hanging with no frame at all.
        #
        # An OpError raised inside primer_runtime.ops may NOT be the same class
        # as the OpError imported at the top of this module when the package is
        # loaded via BOTH the installed dist AND the `runtime` pythonpath entry
        # (two module objects → split class identity; happens under
        # pytest-xdist in CI). In that case `except OpError` above misses it and
        # we land here. Duck-type it so a path-escape still reports its real
        # code (EACCES) rather than being masked as EINTERNAL. ErrorCode is a
        # StrEnum, so the foreign copy's .code still serialises to "EACCES".
        if type(exc).__name__ == "OpError" and hasattr(exc, "code") and hasattr(exc, "message"):
            code, message = exc.code, exc.message
        else:
            log.exception("pty_open validation failed unexpectedly (req_id=%d)", req_id)
            code, message = ErrorCode.EINTERNAL, f"pty_open: {exc}"
        await send(serialize(Response(
            req_id=req_id, ok=False,
            error={"code": code, "message": message},
        )))
        return

    proc_env = dict(os.environ)
    if env_extra:
        proc_env.update(env_extra)
    # Terminal apps need a TERM; default to a widely-supported value.
    proc_env.setdefault("TERM", "xterm-256color")

    # ---- Spawn the child attached to a pty ------------------------------
    master_fd, slave_fd = pty.openpty()
    os.set_blocking(master_fd, False)  # a write the pty cannot take must never block the loop (GI-3)

    def _child_preexec() -> None:
        # Start a new session and make the pty slave the controlling
        # terminal so the shell gets proper job control (Ctrl-C, SIGHUP on
        # close, foreground process groups). Runs post-fork in the child.
        os.setsid()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        except OSError:
            pass

    try:
        _set_winsize(master_fd, cols, rows)
        proc = await start_to_the_end(
            *cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=workdir,
            env=proc_env,
            preexec_fn=_child_preexec,
        )
        remember_group(proc.pid)
    except (OSError, ValueError) as exc:
        os.close(master_fd)
        os.close(slave_fd)
        await send(serialize(Response(
            req_id=req_id, ok=False,
            error={"code": ErrorCode.EINTERNAL, "message": f"pty_open: spawn failed: {exc}"},
        )))
        return
    except asyncio.CancelledError:
        os.close(master_fd)
        os.close(slave_fd)
        raise

    # Parent keeps only the master end.
    os.close(slave_fd)

    session = PtySession(req_id, master_fd, proc)
    session.task = asyncio.current_task()
    registry.add(session)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue(
        maxsize=_OUTPUT_QUEUE_MAX_CHUNKS
    )
    dropped_chunks = 0

    def _on_readable() -> None:
        nonlocal dropped_chunks
        try:
            data = os.read(master_fd, _READ_CHUNK)
        except BlockingIOError:
            return  # nothing to read after all; not EOF
        except OSError:
            data = b""  # EIO on Linux after the child exits == EOF
        if _enqueue_output(queue, data):
            dropped_chunks += 1
        if not data:
            if dropped_chunks:
                log.warning(
                    "pty req_id=%d dropped %d output chunk(s): consumer "
                    "could not keep up (queue capped at %d chunks)",
                    req_id, dropped_chunks, _OUTPUT_QUEUE_MAX_CHUNKS,
                )
            loop.remove_reader(master_fd)

    # Start draining the master fd, then announce readiness. Output waits in the queue until the announcement is out,
    # and an announcement that cannot be sent (the client left) runs the teardown below instead of leaking the child
    # and the master fd (GI-14).
    loop.add_reader(master_fd, _on_readable)

    try:
        await send(serialize(Event(req_id=req_id, event="pty_open")))
        while True:
            chunk = await queue.get()
            if not chunk:
                break  # EOF: child closed the pty (exited)
            await send(serialize(Event(
                req_id=req_id,
                event="data",
                data={"data_b64": base64.b64encode(chunk).decode()},
            )))
    except asyncio.CancelledError:
        # WS disconnect / cancel_all — fall through to teardown, re-raise
        # after cleanup so the cancellation propagates.
        session._closed = True
        loop.remove_reader(master_fd)
        loop.remove_writer(master_fd)
        session.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except (TimeoutError, ProcessLookupError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()  # reap — mirrors the normal-teardown path
            except ProcessLookupError:
                pass
        _safe_close(master_fd)
        registry.remove(req_id)
        raise
    except Exception:
        log.exception("Unexpected error in PTY session req_id=%d", req_id)
    finally:
        loop.remove_reader(master_fd)
        loop.remove_writer(master_fd)

    # ---- Normal teardown: reap the child, emit exit ---------------------
    session._closed = True
    if proc.returncode is None:
        session.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except (TimeoutError, ProcessLookupError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except ProcessLookupError:
                pass
    _safe_close(master_fd)
    registry.remove(req_id)

    code = proc.returncode if proc.returncode is not None else -1
    try:
        await send(serialize(Event(req_id=req_id, event="exit", data={"code": code})))
    except Exception:  # noqa: BLE001 — ws may already be closed
        pass


def _safe_close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Public helper called from server.py
# ---------------------------------------------------------------------------


def start_pty(
    req_id: int,
    args: dict[str, Any],
    workspace_root: str,
    send: Callable[[str], Coroutine[Any, Any, None]],
    registry: PtyRegistry,
) -> asyncio.Task[None]:
    """Spawn a PTY session task for a ``pty_open`` op; returns the task.

    The task registers itself in *registry* under *req_id*; the control ops
    (``pty_stdin`` / ``pty_resize`` / ``pty_close``) look it up by
    ``target_req_id``. The server ignores the returned task (the registry
    owns lifecycle); tests await it for deterministic completion.
    """
    # The task binds itself onto its PtySession (via asyncio.current_task)
    # right after the spawn, so cancel_all() can reach it. A done-callback
    # is a belt-and-suspenders deregister in case the body raised before its
    # own teardown ran (req_ids are unique per connection, so no reuse race).
    registry.opening(req_id)  # before the caller can read the next request, which may be input for this terminal
    task = asyncio.create_task(
        _run_pty(req_id, args, workspace_root, send, registry),
        name=f"pty:{req_id}",
    )
    task.add_done_callback(lambda t: registry.remove(req_id))
    task.add_done_callback(lambda t: forget_dead_groups())
    return task
