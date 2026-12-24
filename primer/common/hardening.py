"""Process-level hardening for the API process."""

from __future__ import annotations

import ctypes
import logging
import sys

logger = logging.getLogger(__name__)

_PR_SET_DUMPABLE = 4

#: macOS's sandbox program, by its full path: it is never looked up along a PATH.
MACOS_SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# macOS only. Closes two unrelated read paths to another process's argv and
# environment (``KERN_PROCARGS2``/``KERN_PROCARGS`` and process-info-pidinfo);
# either rule alone leaves the other path open, so both are needed together.
# The allow re-opens process-info-pidinfo for a sandboxed process's own
# children (same-sandbox only), which ``lsof`` needs on itself. The sysctl
# deny has to match by name PREFIX: an exact-name deny, tried against both
# ``kern.procargs2`` and the older ``kern.procargs`` (no "2"), still leaked
# the data in both cases; only the prefix match closed it.
# Order matters wherever this is spliced in: seatbelt is last-match-wins, so
# these must come after any earlier ``(allow sysctl-read)``.
MACOS_PROCESS_INFO_RULES = (
    "(deny process-info-pidinfo)",
    "(allow process-info-pidinfo (target same-sandbox))",
    '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
)

# A confined program keeps to its own terminal: no other terminal or serial device is read. Its own controlling
# terminal, ``/dev/tty``, does not match. Spliced in after any broad ``file-read*`` allow.
MACOS_OWN_TERMINAL_RULE = r'(deny file-read-data (regex #"^/dev/(tty|pty|cu\.)."))'

# macOS only. A sandboxed process may stop what it started, and nothing outside its own sandbox.
MACOS_OWN_SIGNALS_RULE = "(allow signal (target same-sandbox))"


def make_non_dumpable() -> bool:
    """Mark this process non-dumpable (``prctl(PR_SET_DUMPABLE, 0)``): its ``/proc/<pid>`` entries become root-owned, so a same-uid child
    (a python tool) cannot read ``/proc/<ppid>/environ`` for the database DSN and provider keys. Linux only; returns False elsewhere or on failure."""
    if sys.platform != "linux":
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except OSError:
        logger.warning("could not mark the process non-dumpable", exc_info=True)
        return False
