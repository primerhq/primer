"""Graceful self restart for the self-repair loop (spec 5.4, plan Task 4).

The flow: ``request_restart`` returns a ticket before any signal is sent,
then after a short delay the process sends itself SIGTERM. The server's own
graceful SIGTERM path (uvicorn's ``timeout_graceful_shutdown``: stop taking
new work, let in-flight calls finish up to the bound, run the lifespan
shutdown) then completes. The server entry points install
``install_restart_signal_handler`` before ``uvicorn.run``; uvicorn saves the
handler current at serve start, restores it once the graceful shutdown is
done, and re-raises the captured signal, so that handler re-executes the
requested restart with ``os.execv`` (an ``atexit`` hook does the same and
stays the fallback for the exits that never go through the signal). The PID
and the container stay, and sessions resume through the existing leases.

Every request is appended to ``<data dir>/self-repair/restarts.jsonl`` so
``last_restart`` has a durable witness of the ask (the ticket itself only
lives in the process that made it).
"""

from __future__ import annotations

import atexit
import json
import os
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

_JOURNAL_DIR_NAME = "self-repair"
_JOURNAL_FILE_NAME = "restarts.jsonl"

_lock = threading.Lock()
_pending: RestartTicket | None = None
_last: RestartTicket | None = None
_reexec_on_exit = False
_timer: threading.Timer | None = None
_atexit_registered = False
_sigterm_installed = False
_previous_sigterm_handler: Any = None


@dataclass(frozen=True)
class RestartTicket:
    """The record of one requested restart, returned before any signal is sent."""

    requested_at: datetime
    reason: str
    pid: int


def request_restart(
    reason: str, *, delay_seconds: float = 1.0, journal_dir: Path | None = None
) -> RestartTicket:
    """Ask this process to restart itself gracefully after ``delay_seconds``.

    Returns the ticket before any signal is sent. After the delay the process
    sends itself SIGTERM and the server's own graceful shutdown path takes
    over; the signal handler the server entry points install with
    ``install_restart_signal_handler`` re-executes the same interpreter and
    arguments (the ``atexit`` hook does the same as the fallback for the
    exits that never go through the signal), so the PID and the container
    stay. A request while one is pending returns the pending ticket and does
    not append a second journal line. ``journal_dir`` is the installation's
    data directory when the caller knows it (the app passes it); the
    ``PRIMER_SQLITE_PATH`` guess below stays only as the fallback.
    """
    global _pending, _last, _reexec_on_exit, _timer, _atexit_registered
    with _lock:
        if _pending is not None:
            return _pending
        ticket = RestartTicket(
            requested_at=datetime.now(UTC), reason=reason, pid=os.getpid()
        )
        _append_journal(ticket, journal_dir=journal_dir)
        _timer = threading.Timer(delay_seconds, _send_sigterm)
        _timer.daemon = True
        _timer.start()
        _pending = ticket
        _last = ticket
        _reexec_on_exit = True
        if not _atexit_registered:
            atexit.register(_reexec_if_requested)
            _atexit_registered = True
    return ticket


def last_restart() -> RestartTicket | None:
    """The most recently requested restart, or None when none has been requested."""
    with _lock:
        return _last


def install_restart_signal_handler() -> None:
    """Install the SIGTERM handler that re-execs a requested restart.

    Call on the main thread before uvicorn installs its own handlers:
    uvicorn saves the current handler as its original, restores it after the
    graceful shutdown, and re-raises the captured signal, so the re-exec is
    delivered through this handler. While no restart is pending the handler
    hands off to the previous one when it is callable, keeps ignoring the
    signal when the process started with SIGTERM ignored, or restores SIG_DFL
    and re-raises otherwise, so a plain SIGTERM still terminates exactly as
    before. Idempotent; a no-op off the main thread, where handlers cannot
    be set.
    """
    global _sigterm_installed, _previous_sigterm_handler
    if threading.current_thread() is not threading.main_thread():
        return
    with _lock:
        if _sigterm_installed:
            return
        _previous_sigterm_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_sigterm)
        _sigterm_installed = True


def _on_sigterm(signum: int, frame: FrameType | None) -> None:
    """Re-exec a requested restart; otherwise behave like the previous handler.

    ``_reexec_if_requested`` replaces the process image (os.execv) when a
    restart was requested, so the hand-off below only runs for a plain
    SIGTERM with no restart pending.
    """
    _reexec_if_requested()
    previous = _previous_sigterm_handler
    if callable(previous):
        previous(signum, frame)
        return
    if previous == signal.SIG_IGN:
        # the process started ignoring SIGTERM; a plain SIGTERM must not
        # turn into a death because the handler was installed
        return
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.raise_signal(signum)


def _data_dir() -> Path:
    """The installation's data directory (the journal's fallback home).

    The parent of ``PRIMER_SQLITE_PATH`` when the operator set it (the
    container entrypoint points it at ``/app/data``), else ``~/.primer/db``
    (the embedded-SQLite default the bootstrap uses for pip and source
    installs). The app passes ``data_dir(config)`` explicitly as
    ``journal_dir``; this guess stays for callers that cannot.
    """
    override = os.environ.get("PRIMER_SQLITE_PATH")
    if override:
        return Path(override).expanduser().parent
    return Path.home() / ".primer" / "db"


def _append_journal(ticket: RestartTicket, *, journal_dir: Path | None = None) -> None:
    base = journal_dir if journal_dir is not None else _data_dir()
    path = base / _JOURNAL_DIR_NAME / _JOURNAL_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        {
            "requested_at": ticket.requested_at.isoformat(),
            "reason": ticket.reason,
            "pid": ticket.pid,
        }
    )
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _send_sigterm() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def _reexec_if_requested() -> None:
    """The atexit hook: re-exec the same command line only for a requested restart.

    A plain shutdown (a stop the operator asked for, a crash that still lets
    the interpreter exit) leaves the flag unset and the process ends.
    """
    global _reexec_on_exit
    if not _reexec_on_exit:
        return
    _reexec_on_exit = False
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


def _reset_for_test() -> None:
    """Clear the module state and cancel a pending timer (test isolation)."""
    global _pending, _last, _reexec_on_exit, _timer, _atexit_registered
    global _sigterm_installed, _previous_sigterm_handler
    with _lock:
        if _timer is not None:
            _timer.cancel()
        _pending = None
        _last = None
        _reexec_on_exit = False
        _timer = None
        _atexit_registered = False
        _sigterm_installed = False
        if (
            threading.current_thread() is threading.main_thread()
            and _previous_sigterm_handler is not None
        ):
            signal.signal(signal.SIGTERM, _previous_sigterm_handler)
            _previous_sigterm_handler = None
