"""Stop a subprocess's whole PROCESS GROUP, not just the process asyncio holds.

The runtime half of ``primer.common.process_group``; keep the two in step. The command starts in its own session
(:data:`NEW_SESSION`) and :func:`stop_process_group` stops that whole group: a process that left the group by starting a
session of its own (``setsid``) was detached deliberately and survives.

On Windows a command runs in a job object (:mod:`primer_runtime.winjob`), and a stop ends the job at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from typing import Any

from primer_runtime.paths import WINDOWS

if WINDOWS:
    from primer_runtime import winjob

logger = logging.getLogger(__name__)

#: ``create_subprocess_*`` keyword that puts the child in its own session and process group.
NEW_SESSION: dict[str, bool] = {"start_new_session": True}

#: How long a stopped command gets to exit on SIGTERM before the group is SIGKILLed.
TERM_GRACE_S = 5.0

#: How long to wait for the group to be gone after the SIGKILL. It cannot be ignored, so a live member still there after it
#: is one that cannot die yet (a process in uninterruptible I/O); a zombie is not (see :func:`_group_has_a_live_member`).
KILL_WAIT_S = 2.0

_POLL_S = 0.01

#: How long what commands left running has on SIGTERM as the runtime stops. Short, so that a parent that gives the
#: runtime a few seconds to stop sees it gone well within them.
STOP_GRACE_S = 1.0

#: How often a runtime that ends its groups as it stops drops the ones that have ended by themselves.
FORGET_EVERY_S = 10.0

#: The groups of commands started here that may still have a live member, kept only after :func:`keep_command_groups`.
_COMMAND_GROUPS: set[int] = set()
_KEEP_GROUPS = False


def keep_command_groups() -> None:
    """Remember each command's group from now on, for a runtime that ends them as it stops
    (:func:`stop_command_groups`). Any other runtime keeps none and never looks for them."""
    global _KEEP_GROUPS
    _KEEP_GROUPS = True


def remember_group(pid: int) -> None:
    """A command started in its own session: its pid is its group id. Not on Windows, where job objects do this work."""
    if _KEEP_GROUPS and not WINDOWS:
        _COMMAND_GROUPS.add(pid)


def forget_dead_groups() -> None:
    """Called as a command ends, and on a timer. Only a group with a live member stays, so that a number the system may
    give to somebody else is not kept."""
    _COMMAND_GROUPS.difference_update([pgid for pgid in _COMMAND_GROUPS if not _group_has_a_live_member(pgid)])


async def keep_forgetting_dead_groups() -> None:
    """:func:`forget_dead_groups` every :data:`FORGET_EVERY_S`, until cancelled: a program a command left behind can end
    in a workspace where no other command ever runs."""
    while True:
        await asyncio.sleep(FORGET_EVERY_S)
        forget_dead_groups()


async def stop_command_groups() -> None:
    """SIGTERM every command group that still has a live member, wait at most :data:`STOP_GRACE_S`, SIGKILL what is
    left. A process that left its group (``setsid``, a job of an interactive shell that has since exited) is not
    reached. Nothing to do on Windows, where the runtime's job ends them."""
    if WINDOWS:
        return
    forget_dead_groups()
    _signal_command_groups(signal.SIGTERM)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STOP_GRACE_S
    while _COMMAND_GROUPS and loop.time() < deadline:
        await asyncio.sleep(_POLL_S)
        forget_dead_groups()
    _signal_command_groups(signal.SIGKILL)


def _signal_command_groups(sig: int) -> None:
    for pgid in _COMMAND_GROUPS:
        with contextlib.suppress(OSError):  # gone since it was looked at, or not ours to signal
            os.killpg(pgid, sig)


# The job of each command running on Windows.
_JOBS: dict[asyncio.subprocess.Process, "winjob.Job"] = {}


async def start_to_the_end(*argv: str, **options: Any) -> asyncio.subprocess.Process:
    """``create_subprocess_exec`` that a cancel cannot cut in half. Not for Windows, where the child starts suspended and
    has started nothing yet; *options* must put the child in a group of its own.

    The child runs as soon as it is forked, while asyncio is still connecting its pipes. Cancelled there, asyncio kills
    that one process and then waits for the pipes, which whatever it has started by then still holds. So the start is
    finished first, the whole group is stopped, and then the cancel goes on.
    """
    start = asyncio.ensure_future(asyncio.create_subprocess_exec(*argv, **options))
    try:
        return await asyncio.shield(start)
    except asyncio.CancelledError:
        while not start.done():  # a further cancel must not cut it either
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([start])
        if not start.cancelled() and start.exception() is None:
            await stop_process_group(start.result())
        raise


async def start_group(cmd: list[str], env_extra: dict[str, str] | None, **options: Any) -> asyncio.subprocess.Process:
    """Start *cmd* so that :func:`stop_process_group` stops everything it starts.

    *env_extra* is laid over the runtime's environment; *options* go to ``create_subprocess_exec``.
    """
    if not WINDOWS:
        env = {**os.environ, **env_extra} if env_extra else None
        return await start_to_the_end(*cmd, env=env, **options, **NEW_SESSION)
    # Off the loop: finding Git's sh asks git, which can take seconds or not answer.
    argv, env = await asyncio.to_thread(winjob.shell_command, cmd, env_extra)
    return await start_in_job(argv, env=env, **options)


async def start_in_job(argv: list[str], **options: Any) -> asyncio.subprocess.Process:
    """Windows only: start *argv* as it is, with no shell, in a job of its own. :func:`stop_process_group` then ends it
    with the programs it started; :func:`release_group` lets the job go once it is over."""
    job = winjob.Job(kill_on_close=False)
    try:
        proc = await asyncio.create_subprocess_exec(*argv, creationflags=winjob.CREATION_FLAGS, **options)
        try:
            job.add(proc.pid)
            winjob.resume(proc.pid)
        except BaseException:
            proc.kill()
            raise
    except BaseException:
        job.close()
        raise
    _JOBS[proc] = job
    return proc


def release_group(proc: asyncio.subprocess.Process) -> None:
    """Forget a command that is over. What it left running goes on."""
    job = _JOBS.pop(proc, None)
    if job is not None:
        job.close()


async def _stop_job(proc: asyncio.subprocess.Process) -> None:
    """Windows has no signal a program could act on, so there is no grace: the job ends with every process in it."""
    job = _JOBS[proc]
    try:
        job.terminate()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + KILL_WAIT_S
        while (proc.returncode is None or job.active()) and loop.time() < deadline:
            await asyncio.sleep(_POLL_S)
    finally:
        _close_the_pipes(proc)


async def stop_process_group(proc: asyncio.subprocess.Process, *, grace_s: float | None = None) -> None:
    """SIGTERM the group ``proc`` leads, give it ``grace_s`` to go, SIGKILL what is left, wait for it, close the pipes.

    On Windows ``proc``'s job is ended instead. Elsewhere ``proc`` must have been started with :data:`NEW_SESSION`. The
    first signal is sent at once and the SIGKILL goes out in a ``finally``, so the caller's write lock is released when
    the SIGKILL has been SENT, not when the group is confirmed gone. The wait is on ``proc.returncode`` and the group,
    NOT ``proc.wait()``: a process that left the group can hold the pipes open for as long as it lives. A CANCEL that
    arrives while it is waiting does not wait it out: the SIGKILL goes out in the ``finally`` and the cancel propagates.

    "No member left" means no LIVE member: a ZOMBIE does not count, because the runtime is PID 1 and orphans are never
    reaped.
    """
    if WINDOWS:
        await _stop_job(proc)
        return
    grace = TERM_GRACE_S if grace_s is None else grace_s
    try:
        _signal_group(proc, signal.SIGTERM)
        try:
            await _wait_gone(proc, grace)
        finally:
            if not _is_gone(proc):
                _signal_group(proc, signal.SIGKILL)
        if not await _wait_gone(proc, KILL_WAIT_S):
            logger.warning(
                "process %s (or a live member of its group) was still there %gs after its SIGKILL: stuck in uninterruptible "
                "I/O? Giving up the wait; the pipes are closed regardless.", proc.pid, KILL_WAIT_S,
            )
    finally:
        _close_the_pipes(proc)


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    """Signal the group ``proc`` leads, once. Only when there is no such group (a process not started in its own session
    leads none) is the process itself signalled, so that it is never signalled twice."""
    try:
        os.killpg(proc.pid, sig)
        return
    except OSError:
        pass          # ProcessLookupError: no such group (or every member is gone); PermissionError: a member changed uid
    if proc.returncode is not None:
        return
    try:
        os.kill(proc.pid, sig)  # not proc.send_signal: its poll could reap the leader first (exit code 255)
    except OSError:
        pass          # ProcessLookupError: gone; PermissionError: it changed uid, and the group signal is all we have


def _is_gone(proc: asyncio.subprocess.Process) -> bool:
    """``proc`` has exited (its exit recorded) and no live member is left in the group it led."""
    if proc.returncode is None:
        return False
    return not _group_has_a_live_member(proc.pid)


def _group_has_a_live_member(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except OSError:
        return False  # ProcessLookupError: empty; PermissionError: a member we cannot signal, nothing more to wait for
    # ``killpg(pgid, 0)`` also succeeds for a ZOMBIE member, so it cannot tell "still dying" from "dead, not reaped".
    live = _live_member_of(pgid)
    return True if live is None else live


def _live_member_of(pgid: int) -> bool | None:
    """Is any process of group ``pgid`` alive, that is, in a state other than zombie (``Z``) or dead (``X``)? None where
    ``/proc`` cannot say (not Linux, or no ``stat`` file could be read at all): the caller then has only ``killpg`` to go
    on. The same body as the local copy (``primer/common/process_group.py``); a test keeps them in step."""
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
            continue  # it exited while we looked, or is not ours to read
        read_any = True
        if group == pgid and state not in (b"Z", b"X"):
            return True
    return False if read_any else None


async def _wait_gone(proc: asyncio.subprocess.Process, within: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not _is_gone(proc):
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_POLL_S)
    return True


def _close_the_pipes(proc: asyncio.subprocess.Process) -> None:
    """Close the subprocess transport (its pipes). asyncio has no public call for this; ``_transport`` is the one
    attribute every supported CPython keeps, and a failure to close is not worth failing the stop for."""
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return
    try:
        transport.close()
    except Exception:  # noqa: BLE001
        logger.debug("closing the pipes of process %s failed", proc.pid, exc_info=True)
