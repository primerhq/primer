"""Kill a subprocess's whole process group: a shell's children otherwise keep the pipes open and outlive the kill.

Start with ``start_new_session=True`` through :func:`start_to_the_end`, and :func:`kill_process_group` on a timeout or
cancel. ``runtime/primer_runtime/process_group.py`` is a copy (it SIGTERMs first): keep the shared helpers in step.
A process that ``setsid``s away survives on purpose.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)


def _inherit_only_stdio() -> None:
    """Runs in the child, before its pipes become 0, 1 and 2. On Linux uvloop passes every inheritable descriptor on, the
    originals of those pipes among them: a program the command leaves running would keep its output open for ever."""
    for name in os.listdir("/proc/self/fd"):
        if int(name) > 2:
            with contextlib.suppress(OSError):      # the listing's own, closed by now
                os.set_inheritable(int(name), False)


#: ``create_subprocess_*`` keyword that puts the child in its own session and process group (POSIX; ignored elsewhere).
NEW_SESSION: dict[str, bool] = {"start_new_session": True} if os.name == "posix" else {}


def command_session() -> dict[str, Any]:
    """:data:`NEW_SESSION` for a command that may leave a program running. Only on uvloop, which runs Python after each
    fork anyway: asyncio closes the descriptors itself, and would start every command more slowly."""
    if sys.platform == "linux" and type(asyncio.get_running_loop()).__module__ == "uvloop":
        return {**NEW_SESSION, "preexec_fn": _inherit_only_stdio}
    return {**NEW_SESSION}


#: Bounds the wait for the SIGKILLed group: only an uninterruptible member can outlast it (a zombie counts as dead).
REAP_TIMEOUT_S = 2.0

_REAP_POLL_S = 0.01


async def kill_process_group(proc: asyncio.subprocess.Process, *, reap_timeout_s: float = REAP_TIMEOUT_S) -> None:
    """SIGKILL the group ``proc`` leads (started with :data:`NEW_SESSION`), wait for it and close its pipes.

    The signal goes first and synchronously, so a cancelled caller has still sent it. Returns once only zombies are left
    (callers then release a write lock), bounded by ``reap_timeout_s``. Not ``proc.wait()``: a ``setsid`` process can hold
    the pipes it waits for. ``os.kill``: ``proc.kill()`` reaps the child, asyncio reports 255. A recycled pid could in theory be hit.
    """
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass          # ProcessLookupError: every member is already gone; PermissionError: a member changed uid
    try:
        _kill_the_process_itself(proc)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + reap_timeout_s
        while not _is_gone(proc):
            if loop.time() >= deadline:
                logger.warning(
                    "process %s (or a live member of its group) was still there %gs after its SIGKILL: stuck in "
                    "uninterruptible I/O? Giving up the wait; the pipes are closed regardless.",
                    proc.pid, reap_timeout_s,
                )
                break
            await asyncio.sleep(_REAP_POLL_S)
    finally:
        _close_the_pipes(proc)


async def start_to_the_end(start: Coroutine[Any, Any, asyncio.subprocess.Process]) -> asyncio.subprocess.Process:
    """Await a ``create_subprocess_*`` call made with :data:`NEW_SESSION` without letting a cancel cut it in half.

    Cancelled mid-start, asyncio kills only the child and waits on pipes its children hold. So finish the start, kill the
    group, then re-raise.
    """
    task = asyncio.ensure_future(start)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():  # a further cancel must not cut it either
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([task])
        if not task.cancelled() and task.exception() is None:
            await kill_process_group(task.result())
        raise


def _is_gone(proc: asyncio.subprocess.Process) -> bool:
    """``proc`` has exited (its exit recorded) and, on POSIX, no live member is left in the group it led."""
    if proc.returncode is None:
        return False
    if os.name != "posix":
        return True
    return not _group_has_a_live_member(proc.pid)


def _group_has_a_live_member(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except OSError:
        return False      # ProcessLookupError: empty; PermissionError: a member we cannot signal, nothing more to wait for
    # ``killpg(pgid, 0)`` also succeeds for a ZOMBIE member, so it cannot tell "still dying" from "dead, not reaped".
    live = _live_member_of(pgid)
    return True if live is None else live


def _live_member_of(pgid: int) -> bool | None:
    """Whether group ``pgid`` has a process that is not a zombie; None where ``/proc`` cannot say."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    read_any = False
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as stat:
                data = stat.read()
            # "pid (comm) state ppid pgrp ...": comm may hold spaces and parentheses, so split after the LAST ")".
            fields = data[data.rindex(b")") + 2:].split()
            state, group = fields[0], int(fields[2])
        except (OSError, ValueError, IndexError):
            continue      # it exited while we looked, or is not ours to read
        read_any = True
        if group == pgid and state not in (b"Z", b"X"):
            return True
    return False if read_any else None


def _close_the_pipes(proc: asyncio.subprocess.Process) -> None:
    """Close the subprocess transport (its pipes). asyncio has no public call for this; ``_transport`` is the one
    attribute every supported CPython keeps, and a failure to close is not worth failing the kill for."""
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return
    try:
        transport.close()
    except Exception:  # noqa: BLE001
        logger.debug("closing the pipes of process %s failed", proc.pid, exc_info=True)


def _kill_the_process_itself(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            os.kill(proc.pid, signal.SIGKILL)     # not proc.kill(): see kill_process_group (its poll reaps the leader)
        else:
            proc.kill()
    except OSError:
        pass              # ProcessLookupError: gone; PermissionError: it changed uid, and the group signal is all we have
