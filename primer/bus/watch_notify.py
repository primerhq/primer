"""Deterministic wake-on-write for ``watch_files`` parks.

A REST write (not an agent inside the workspace) may not fire an inotify side-effect the host watcher observes, or may
race its scan window. This module lets the write endpoint explicitly wake any ``watch_files``-parked session in the
workspace whose watched paths match the written path.

It reuses the resume path end-to-end: the same parked-session query the :class:`~primer.bus.watcher.WatcherManager`
uses, and the same change-payload shape the inotify watcher publishes, to the park's ``parked_event_key``. The unchanged
:class:`~primer.bus.listener.YieldEventListener` flips the park to resumable; inotify stays the backstop and this makes
a Studio edit deterministic.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import PurePosixPath

from primer.bus.watcher import _find_active_watch_parks
from primer.int.event_bus import EventBus


logger = logging.getLogger(__name__)


def _normalise(path: str) -> str:
    """Normalise a workspace-relative path to forward slashes, no leading
    ``./`` and no surrounding slashes — the form the watched globs use."""
    p = path.replace("\\", "/").strip("/")
    if p.startswith("./"):
        p = p[2:]
    return p


def path_matches_watch(path: str, watched: str) -> bool:
    """Does ``path`` (workspace-relative) fall under the watched spec?

    ``watched`` is an exact file, a glob (``src/*.py``, ``**/*.ts``) or a directory (``src``), which matches anything
    beneath it. Matching is workspace-relative and POSIX-flavoured.
    """
    p = _normalise(path)
    w = _normalise(watched)
    if not w:
        # An empty / "." watch covers the whole workspace.
        return True
    if p == w:
        return True
    # Recursive glob (``**``) crosses path separators — fnmatch's ``*``
    # already spans ``/``, so it is the right tool for these patterns.
    if "**" in w:
        if fnmatch(p, w):
            return True
    else:
        # Segment-aware glob: ``src/*.py`` matches ``src/app.py`` but not ``src/sub/app.py``; PurePosixPath.match keeps
        # ``*`` in one segment.
        try:
            if PurePosixPath(p).match(w):
                return True
        except ValueError:
            pass
    # Directory watch (no glob metacharacters): ``src`` matches ``src/anything`` at any depth. A glob like ``src/*`` is
    # handled above.
    if not any(ch in w for ch in "*?["):
        if p.startswith(w + "/"):
            return True
    return False


def _change_payload(path: str, event_type: str = "modified") -> dict:
    """Build the same change-batch payload shape the inotify watcher
    publishes for a single changed file (``modified``, ``created`` or ``deleted``)."""
    return {
        "changes": [
            {
                "path": _normalise(path),
                "event_type": event_type,
                "mtime_after": datetime.now(timezone.utc).isoformat(),
            }
        ]
    }


async def wake_watch_files_on_write(
    *,
    workspace_id: str,
    path: str,
    scheduler,
    event_bus: EventBus,
    event_type: str = "modified",
) -> int:
    """Wake every ``watch_files``-parked session in ``workspace_id`` whose watched paths match the just-changed
    ``path``.

    Queries the scheduler for active ``watch:*`` parks, filters to this workspace, glob-matches ``path`` against each
    park's watched ``paths``, and on a match publishes the inotify-shaped change payload to the park's key; the
    :class:`~primer.bus.listener.YieldEventListener` flips the row. Returns the number of parks woken. Best-effort: a
    per-park failure only surfaces as the bus itself reports.
    """
    parks = await _find_active_watch_parks(scheduler)
    # A detached watch_files call stores a WAIT, not a park: the write wakes its paths too, on the same publish path.
    # The scheduler carries the storage provider, as _iter_parks reads it.
    storage = getattr(scheduler, "_storage", None)
    if storage is not None:
        from primer.session.waits import find_waits

        for wait in await find_waits(storage, key_prefix="watch:"):
            meta = wait.resume_metadata or {}
            parks.append({
                "event_key": wait.event_keys[0],
                "workspace_id": wait.workspace_id,
                "paths": list(meta.get("paths") or []),
            })
    woken = 0
    for park in parks:
        if park.get("workspace_id") != workspace_id:
            continue
        event_key = park.get("event_key")
        if not event_key or not event_key.startswith("watch:"):
            continue
        watched_paths = park.get("paths") or []
        if not any(path_matches_watch(path, w) for w in watched_paths):
            continue
        await event_bus.publish(event_key, _change_payload(path, event_type))
        woken += 1
    return woken


async def wake_watchers_best_effort(
    *,
    workspace_id: str,
    path: str,
    scheduler,
    event_bus,
    event_type: str = "modified",
) -> None:
    """:func:`wake_watch_files_on_write` for a door that has already changed the file: never raises (a wake failure must
    not fail the write) and does nothing without a scheduler and a bus. Every door that changes workspace files calls
    this: the REST write, delete, move and mkdir routes and the MCP write and delete tools.
    """
    if scheduler is None or event_bus is None:
        return
    try:
        await wake_watch_files_on_write(
            workspace_id=workspace_id, path=path, scheduler=scheduler, event_bus=event_bus, event_type=event_type,
        )
    except Exception:  # noqa: BLE001 - the wake is best-effort
        logger.exception("wake_watch_files_on_write failed for workspace=%r path=%r", workspace_id, path)


__all__ = [
    "path_matches_watch",
    "wake_watch_files_on_write",
    "wake_watchers_best_effort",
]
