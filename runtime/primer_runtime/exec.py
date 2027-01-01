"""Exec op handler for the workspace runtime.

Spawns a subprocess with ``asyncio.create_subprocess_exec``, streams stdout
and stderr to the caller as :class:`~protocol.Event` frames, and emits a
final ``exit`` event once the process terminates.

Usage (from server.py)::

    from primer_runtime.exec import run_exec

    # Inside the WS handler, after receiving an exec request:
    async for event in run_exec(req_id, args, workspace_root):
        await ws.send_str(serialize(event))

The generator handles its own timeout and subprocess teardown.  Callers only
need to iterate and forward frames; cancellation propagates naturally when the
caller's task is cancelled (e.g. on WS disconnect).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import pathlib
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import nullcontext
from functools import partial
from typing import Any

from primer_runtime.browser_files import command_env
from primer_runtime.locks import WorkspaceLockTable
from primer_runtime.ops import OpError, _resolve_safe, _strict_write_locking, _subprocess_timeout
from primer_runtime.process_group import (
    forget_dead_groups,
    release_group,
    remember_group,
    start_group,
    stop_process_group,
)
from primer_runtime.protocol import ErrorCode, Event, Response, serialize

log = logging.getLogger(__name__)

_CHUNK_SIZE: int = 4096
# Most output events one exec holds while its client is slow (the PTY path caps the same queue at 256).
_QUEUE_MAX: int = 256
# Most input a command with an open input leaves unread.
_STDIN_PENDING_MAX: int = 32 * 1024 * 1024


async def _browser_env(args: dict[str, Any], workspace_root: str) -> dict[str, str]:
    """The variables that give a command its session's browser, when primer asks. It costs the live view at most."""
    session, state = args.get("browser_session"), args.get("browser_state")
    if os.name != "posix" or not (isinstance(session, str) and session and isinstance(state, str) and state):
        return {}
    try:
        path = _resolve_safe(state, workspace_root)
    except (OpError, OSError, RuntimeError, ValueError):   # RuntimeError: a loop of links, before Python 3.13
        return {}
    return await asyncio.to_thread(command_env, os.environ, path, session)


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------


async def _feed_stdin(
    stdin: asyncio.StreamWriter, first: bytes, keep_open: Callable[[asyncio.StreamWriter], None] | None,
) -> None:
    """Write *first*, then close the pipe, or hand it to *keep_open*.

    It runs beside the readers and under the timeout of the exec: a command that reads little, or that writes a lot
    before it reads, would block a writer that had to finish first.
    """
    try:
        stdin.write(first)
        if keep_open is not None:
            keep_open(stdin)        # only now: later input must not come before the first bytes
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        if keep_open is None:
            try:
                stdin.close()
            except Exception:  # noqa: BLE001 - the transport may already be closed by the stop
                pass


async def run_exec(
    req_id: int,
    args: dict[str, Any],
    workspace_root: str,
    locks: WorkspaceLockTable,
    on_stdin: Callable[[asyncio.StreamWriter], None] | None = None,
) -> AsyncIterator[Event]:
    """Async generator that runs a subprocess and yields streaming events.

    Tier-B write locking: unless ``access == "read"`` (which acquires nothing),
    the chosen lock context is held around the ENTIRE subprocess lifetime - the
    generator keeps it for as long as the process streams. A ``write`` exec that
    declares ``writes`` globs holds the sorted per-path locks; otherwise it holds
    the workdir SCOPE lock (the workspace root when strict-write-locking is on,
    else the resolved workdir), so concurrent writers to the same directory
    serialize while reads never wait.

    With ``stdin_open`` the input stays open after ``stdin_b64``: *on_stdin* gets the pipe, and only a ``timeout_s`` the
    request names limits the command, because a conversation may last longer than the default.

    Yields
    ------
    Event
        ``event="stdout"`` or ``event="stderr"`` carrying ``data_b64`` for
        each chunk, then a final ``event="exit"`` with ``code`` (and
        ``timed_out=True`` if the timeout was exceeded).

    Raises
    ------
    OpError
        If *workdir* escapes the workspace root, or *cmd* is empty.
    """
    cmd: list[str] = args.get("cmd", [])
    access: str = (args.get("access") or "write").lower()
    writes = args.get("writes")
    # The configured subprocess deadline (PRIMER_SUBPROCESS_TIMEOUT_SECONDS,
    # default 120 s) instead of a hard 60 s: init commands and every other
    # default-timeout exec get the same bound the local backend uses for its
    # subprocesses (review 2026-11-23, 5.5). An explicit timeout_s still wins.
    timeout_s: float | None = float(args.get("timeout_s") or _subprocess_timeout())
    stdin_b64: str = args.get("stdin_b64") or ""
    stdin_open: bool = args.get("stdin_open") is True
    if stdin_open and not args.get("timeout_s"):
        timeout_s = None
    workdir_raw: str | None = args.get("workdir")
    env_extra: dict[str, str] | None = args.get("env")

    if not cmd:
        raise OpError(ErrorCode.EPROTOCOL, "exec: 'cmd' must be a non-empty list")

    if browser := await _browser_env(args, workspace_root):
        env_extra = {**browser, **(env_extra or {})}

    # Resolve workdir with path-safety check
    if workdir_raw is not None:
        workdir = str(_resolve_safe(workdir_raw, workspace_root))
    else:
        workdir = workspace_root

    # Choose the Tier-B lock context held around the ENTIRE subprocess lifetime.
    #   read:            acquires nothing (nullcontext).
    #   write + writes:  the sorted declared per-path locks.
    #   write (default): the workdir scope lock (workspace root when strict, else
    #                    the resolved workdir).
    if access == "read":
        lock_ctx: Any = nullcontext()
    elif writes:
        resolved_writes = [str(_resolve_safe(w, workspace_root)) for w in writes]
        lock_ctx = locks.hold_paths(resolved_writes)
    else:
        if _strict_write_locking():
            scope = str(pathlib.Path(workspace_root).resolve())
        else:
            scope = str(pathlib.Path(workdir).resolve())
        lock_ctx = locks.hold_scope(scope)

    async with lock_ctx:
        # Decode optional stdin
        stdin_bytes: bytes | None = b"" if stdin_open else None
        if stdin_b64:
            try:
                stdin_bytes = base64.b64decode(stdin_b64)
            except Exception as exc:
                raise OpError(ErrorCode.EPROTOCOL, f"exec: invalid base64 for stdin_b64: {exc}")

        stdin_pipe = asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL

        # Its own session (on Windows its own job), so every way out of the exec but the command finishing can stop
        # the WHOLE group (primer_runtime.process_group): the command is usually ``/bin/sh -c ...``, which forks, and
        # signalling only the shell left its children running with the pipes and the write lock.
        proc = await start_group(
            cmd,
            env_extra,
            stdin=stdin_pipe,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workdir,
        )
        remember_group(proc.pid)

        # Collect events in an async queue so stdout/stderr can be read concurrently. Bounded like the PTY's: a
        # full queue stops the readers, the pipe fills and the command blocks on its output while the client is slow,
        # instead of the whole output piling up in the runtime's memory.
        queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=_QUEUE_MAX)

        async def _reader(stream: asyncio.StreamReader, event_name: str) -> None:
            while True:
                try:
                    chunk = await stream.read(_CHUNK_SIZE)
                except Exception:
                    break
                if not chunk:
                    break
                await queue.put(
                    Event(
                        req_id=req_id,
                        event=event_name,
                        data={"data_b64": base64.b64encode(chunk).decode()},
                    )
                )
            await queue.put(None)  # sentinel: this reader is done

        assert proc.stdout is not None
        assert proc.stderr is not None

        stdout_task = asyncio.create_task(_reader(proc.stdout, "stdout"))
        stderr_task = asyncio.create_task(_reader(proc.stderr, "stderr"))

        helper_tasks = [stdout_task, stderr_task]
        if stdin_bytes is not None and proc.stdin is not None:
            keep_open = on_stdin if stdin_open else None
            helper_tasks.append(asyncio.create_task(_feed_stdin(proc.stdin, stdin_bytes, keep_open)))

        # We expect exactly two sentinels (one per reader)
        sentinels_remaining = 2
        timed_out = False
        finished = False

        try:
            async with asyncio.timeout(timeout_s):
                while sentinels_remaining > 0:
                    item = await queue.get()
                    if item is None:
                        sentinels_remaining -= 1
                    else:
                        yield item

                # Wait for process to exit (readers already drained)
                if stdin_open:
                    proc.stdin.close()      # or wait() waits for a program left running that holds the other end
                await proc.wait()
            finished = True

        except TimeoutError:
            timed_out = True
        finally:
            # EVERY way out of the exec but the command finishing stops the
            # whole group: the timeout, a cancel, and a generator closed where
            # it is suspended at a ``yield``. Keyed on ``finished`` and not on
            # ``proc.returncode``: the shell can be gone while a job it left
            # behind, still in the group, is not. A consumer cancel that arrives
            # while the stop is waiting does not wait it out.
            try:
                if not finished:
                    await stop_process_group(proc)
            finally:
                release_group(proc)
                for task in helper_tasks:
                    task.cancel()
                try:
                    await asyncio.gather(*helper_tasks, return_exceptions=True)
                except Exception:
                    pass
                forget_dead_groups()

        if timed_out:
            yield Event(
                req_id=req_id,
                event="exit",
                data={"code": -1, "timed_out": True},
            )
        else:
            returncode = proc.returncode if proc.returncode is not None else -1
            yield Event(
                req_id=req_id,
                event="exit",
                data={"code": returncode},
            )


# ---------------------------------------------------------------------------
# Exec-as-task: keep the runtime message loop free while an exec streams
# ---------------------------------------------------------------------------


class ExecRegistry:
    """Per-connection map of in-flight exec stream tasks, by the req_id they were requested under.

    Mirrors :class:`~primer_runtime.pty_op.PtyRegistry` for the exec op: the
    server spawns each ``exec`` as a tracked task so a long-running exec never
    blocks the single runtime message loop (which also services
    ``pty_stdin``/``pty_resize`` and file ops).  ``cancel`` serves the
    ``exec_cancel`` op (one exec, by req_id) and ``cancel_all`` is invoked on
    WS close to tear down any exec still streaming.
    """

    def __init__(self) -> None:
        self._tasks: dict[int, asyncio.Task[None]] = {}
        # The inputs of the commands started with ``stdin_open``.
        self._inputs: dict[int, asyncio.StreamWriter] = {}

    def add(self, req_id: int, task: asyncio.Task[None]) -> None:
        self._tasks[req_id] = task

    def discard(self, req_id: int, task: asyncio.Task[None]) -> None:
        """Forget *task*; a no-op if *req_id* now belongs to another task (a client that reuses a req_id)."""
        if self._tasks.get(req_id) is task:
            del self._tasks[req_id]
            self._inputs.pop(req_id, None)

    def keep_input(self, req_id: int, writer: asyncio.StreamWriter) -> None:
        self._inputs[req_id] = writer

    def write_stdin(self, req_id: int, data: bytes) -> bool:
        """Queue more input for the command requested under *req_id*; ``False`` if none with an open input is running.

        It never waits for a slow command: past ``_STDIN_PENDING_MAX`` unread bytes it raises ``BufferError`` and writes
        nothing.
        """
        writer = self._inputs.get(req_id)
        if writer is None or writer.is_closing():
            return False
        waiting = writer.transport.get_write_buffer_size()
        if waiting + len(data) > _STDIN_PENDING_MAX:
            raise BufferError(f"input refused: {waiting} bytes are waiting to be read, at most {_STDIN_PENDING_MAX} may")
        writer.write(data)
        return True

    def in_flight(self, req_id: int) -> bool:
        """Whether an exec requested under *req_id* is registered and not done (one that is being stopped still is).

        The registry holds ONE task per req_id, so the server refuses an ``exec`` under a req_id for which this is true:
        registering a second would drop the first from the registry, out of reach of ``cancel`` and of ``cancel_all``.
        """
        task = self._tasks.get(req_id)
        return task is not None and not task.done()

    def cancel(self, req_id: int) -> bool:
        """Cancel the in-flight exec requested under *req_id*; ``False`` if none is running (never started, or finished).

        Idempotent: an exec that is already being stopped is not cancelled again, since a second cancel of the task is what
        cuts the command's SIGTERM grace short (see ``run_exec``), and a client that repeats ``exec_cancel`` must not be
        able to do that. It still answers ``True``: the exec is in flight until its stop is done.
        """
        task = self._tasks.get(req_id)
        if task is None or task.done():
            return False
        if not task.cancelling():
            task.cancel()
        return True

    def cancel_all(self) -> None:
        """Cancel every in-flight exec task (called on WS close)."""
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        self._inputs.clear()


# Strong references to the lifecycle broadcasts in flight (see ``_announce``): the loop keeps only weak ones to its tasks.
_BROADCASTS: set[asyncio.Task[None]] = set()


def _broadcast_done(task: asyncio.Task[None]) -> None:
    _BROADCASTS.discard(task)
    if not task.cancelled():
        task.exception()                # retrieved: nobody awaits it any more once the exec task was cancelled


async def _announce(broadcaster: Any, kind: str, data: dict[str, Any]) -> None:
    """Broadcast a lifecycle event so that a cancel of the exec task cannot cut it off.

    Awaited directly, a cancel would abandon the ``exec_exited`` fan-out half done. Here the broadcast runs as its own
    task and the exec task only waits for it behind a shield: a cancel ends the exec task and leaves the broadcast to
    finish. ``exec_started`` is deliberately not announced this way: a cancel there may leave that fan-out half done,
    and the ``finally`` still announces ``exec_exited``.
    """
    task = asyncio.ensure_future(broadcaster.broadcast(kind, data))
    _BROADCASTS.add(task)
    task.add_done_callback(_broadcast_done)
    await asyncio.shield(task)


async def _run_exec_stream(
    req_id: int,
    args: dict[str, Any],
    workspace_root: str,
    locks: WorkspaceLockTable,
    send: Callable[[str], Coroutine[Any, Any, None]],
    broadcaster=None,
    on_stdin: Callable[[asyncio.StreamWriter], None] | None = None,
) -> None:
    """Task body: drive :func:`run_exec` and forward its frames via *send*.

    Preserves the original inline framing exactly — streaming
    ``stdout``/``stderr``/``exit`` events in order, an ``OpError`` mapped to a
    single-shot ``ok=false`` Response, and any other exception mapped to
    ``EINTERNAL`` — the only change is that this now runs off the message loop
    as its own task.  Per-req_id output ordering is unchanged (a single task
    awaits each ``send`` in turn).
    """
    agen = run_exec(req_id, args, workspace_root, locks, on_stdin)
    # Lifecycle broadcast (EVENTS_SUBSCRIBE subscribers): started before
    # the stream, exited with the exit event's code. Never raises.
    import time as _time

    cmd = list(args.get("cmd") or [])
    t0 = _time.monotonic()
    exit_code = None
    try:
        # Inside the try so that the ``finally`` always announces ``exec_exited`` once ``exec_started`` was begun: an
        # ``exec_cancel`` that lands while the start is being announced ends the task before the command ever runs,
        # and subscribers must not be left with a start that has no end.
        if broadcaster is not None:
            await broadcaster.broadcast("exec_started", {
                "cmd": cmd, "workdir": args.get("workdir"),
            })
        async for event in agen:
            if event.event == "exit" and isinstance(event.data, dict):
                exit_code = event.data.get("code")
            await send(serialize(event))
    except OpError as exc:
        await send(serialize(Response(
            req_id=req_id, ok=False,
            error={"code": exc.code, "message": exc.message},
        )))
    except asyncio.CancelledError:
        # WS close / cancel_all: close the generator so run_exec's own
        # CancelledError/GeneratorExit teardown reaps the subprocess and
        # cancels its reader tasks, then propagate the cancellation.
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Unexpected error handling exec op")
        await send(serialize(Response(
            req_id=req_id, ok=False,
            error={"code": ErrorCode.EINTERNAL, "message": str(exc)},
        )))
    finally:
        # Idempotent: a no-op if the generator already ran to completion or
        # unwound via an exception; on the cancel-at-send window it throws
        # GeneratorExit into run_exec so its teardown (reader-task cancel +
        # subprocess terminate/reap) still runs.
        await agen.aclose()
        if broadcaster is not None:
            await _announce(broadcaster, "exec_exited", {
                "cmd": cmd,
                "exit_code": exit_code,
                "duration_ms": max(0, int((_time.monotonic() - t0) * 1000)),
            })


def start_exec(
    req_id: int,
    args: dict[str, Any],
    workspace_root: str,
    locks: WorkspaceLockTable,
    send: Callable[[str], Coroutine[Any, Any, None]],
    registry: ExecRegistry,
    broadcaster=None,
) -> asyncio.Task[None]:
    """Spawn a tracked exec stream task; returns it (tests await it).

    The task is registered in *registry* under *req_id* so ``cancel`` (the
    ``exec_cancel`` op) and ``cancel_all`` (WS close) can reach it, and a
    done-callback deregisters it on completion.
    """
    task = asyncio.create_task(
        _run_exec_stream(
            req_id, args, workspace_root, locks, send,
            broadcaster=broadcaster,
            on_stdin=partial(registry.keep_input, req_id),
        ),
        name=f"exec:{req_id}",
    )
    registry.add(req_id, task)
    task.add_done_callback(lambda done: registry.discard(req_id, done))
    return task
