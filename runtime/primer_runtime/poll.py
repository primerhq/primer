"""A polling file-change poller that never follows a link.

``watchfiles``' own poller walks through symlinks, and one link to a folder it may not read ends the whole
watch (the ignore setting does not help). This poller walks with :func:`os.scandir` instead: it never follows a
link (a link is an entry like any other, recorded and left alone), skips a folder it may not read or that
vanished mid-walk instead of ending the watch, and compares modification time in nanoseconds plus size, so a
folder deleted and made again is seen.

The watcher object has the shape :func:`primer_runtime.watch._build_watcher` drives: ``watch(debounce_ms,
step_ms, timeout_ms, stop_event)`` returns a set of ``(Change, path)`` pairs, ``"timeout"`` when nothing
changed in time, ``"stop"`` when the stop event is set; ``with watcher:`` closes it. It is used when
``WATCHFILES_FORCE_POLLING`` is set, which is for folders on file systems that give no change events. On Windows a
folder lists a file's new size and time only once whoever writes it has closed it, so such a write is seen then.

The pause after every walk, one that found changes too, is 0.3 s or five times that walk, whichever is longer, so
a watch costs a bounded share of one core on a big tree however often its files change; the pause is slept in slices
no longer than :data:`_STOP_POLL_S`, so a stop that is asked for lands within a fraction of a second.

How this differs from ``watchfiles``' own poller, for those who set ``WATCHFILES_FORCE_POLLING``: links are not
followed, so a change seen only through a link is not reported; ``WATCHFILES_POLL_DELAY_MS`` and
``WATCHFILES_IGNORE_PERMISSION_DENIED`` are not read (the pause is as above, and a folder that may not be read is
always skipped); and the debounce and step that ``watch`` is given are not used.
"""

from __future__ import annotations

import contextlib
import os
import stat
import time
from threading import Event

from watchfiles import Change

#: Shortest pause between walks, in seconds.
MIN_PAUSE_S: float = 0.3
#: The pause is this many times the last walk, when that is longer than :data:`MIN_PAUSE_S`.
PAUSE_FACTOR: float = 5.0
#: The pause is slept in slices no longer than this, so that a stop lands promptly.
_STOP_POLL_S: float = 0.25


def polling_requested() -> bool:
    """Whether ``WATCHFILES_FORCE_POLLING`` asks for the polling watcher (watchfiles' own reading of it)."""
    value = os.environ.get("WATCHFILES_FORCE_POLLING", "")
    return bool(value.strip()) and value.strip().lower() not in {"false", "disable", "disabled"}


def _pause_after(walk_time: float) -> float:
    """The pause after a walk: 0.3 s or five times the walk, whichever is longer."""
    return max(MIN_PAUSE_S, PAUSE_FACTOR * walk_time)


def _walk(dirs: list[str]) -> dict[str, tuple[int, int]]:
    """One walk: every entry under *dirs* as ``path -> (mtime_ns, size)``.

    ``os.scandir`` only, and :meth:`os.DirEntry.stat` with ``follow_symlinks=False``: a link (on Windows a junction
    too) is recorded as the entry it is, never walked into. A folder that may not be read, or vanished while the walk
    was running, is skipped; the watch goes on with the rest.
    """
    snapshot: dict[str, tuple[int, int]] = {}
    # A watched folder that has since become a link is left alone, like any other link.
    stack = [top for top in dirs if not (os.path.islink(top) or os.path.isjunction(top))]
    while stack:
        current = stack.pop()
        try:
            entries = os.scandir(current)
        except OSError:
            continue  # unreadable or gone: skipped, the watch does not end
        with entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue  # vanished between the listing and the stat
                snapshot[entry.path] = (st.st_mtime_ns, st.st_size)
                if stat.S_ISDIR(st.st_mode) and not entry.is_junction():  # a junction is a link to a folder
                    stack.append(entry.path)
    return snapshot


def _diff(old: dict[str, tuple[int, int]], new: dict[str, tuple[int, int]]) -> set[tuple[Change, str]]:
    """What changed between two snapshots: added, modified (time in nanoseconds or size moved), deleted."""
    changes: set[tuple[Change, str]] = set()
    for path, meta in new.items():
        if path not in old:
            changes.add((Change.added, path))
        elif old[path] != meta:
            changes.add((Change.modified, path))
    for path in old:
        if path not in new:
            changes.add((Change.deleted, path))
    return changes


class PollWatcher:
    """A drop-in for the watcher object ``watch.py`` drives, built on :func:`_walk`.

    The first walk (in the constructor) is the baseline: changes made after it are reported. ``watch`` waits out
    the pause that the last walk left (see :func:`_pause_after`), walks, and returns what changed; with nothing
    changed it goes on until *timeout_ms* has passed, then returns ``"timeout"``. A set stop event ends it with
    ``"stop"`` between slices of the pause. A watched folder is reported itself too: made, changed or removed.
    """

    def __init__(self, dirs: list[str]) -> None:
        self.dirs = list(dirs)
        self.snapshot: dict[str, tuple[int, int]] = {}
        self._next_walk = 0.0  # ``time.monotonic()`` before which no walk starts
        self._look()  # the baseline

    def __enter__(self) -> "PollWatcher":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def _look(self) -> set[tuple[Change, str]]:
        """Walk once, keep what is there now, set when the next walk may start, and say what changed."""
        started = time.monotonic()
        found = _walk(self.dirs)
        for top in self.dirs:  # the folder itself, so that removing it is seen even when it was empty
            with contextlib.suppress(OSError):
                st = os.lstat(top)
                found[top] = (st.st_mtime_ns, st.st_size)
        changes = _diff(self.snapshot, found)
        self.snapshot = found
        ended = time.monotonic()
        self._next_walk = ended + _pause_after(ended - started)
        return changes

    def watch(
        self, debounce_ms: int, step_ms: int, timeout_ms: int, stop_event: Event,
    ) -> set[tuple[Change, str]] | str:
        """One blocking wait: changes as a set, ``"timeout"`` when *timeout_ms* passed with none, ``"stop"``
        when the stop event is set."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            while True:  # the pause after the last walk, cut short by a stop or by the timeout
                if stop_event.is_set():
                    return "stop"
                remaining = min(self._next_walk, deadline) - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(_STOP_POLL_S, remaining))
            if time.monotonic() >= self._next_walk:
                changes = self._look()
                if changes:
                    return changes
            if time.monotonic() >= deadline:
                return "timeout"
