"""Watch op handler for the workspace runtime.

Uses ``watchfiles`` (inotify-backed on Linux) to push file-change events to
subscribers.  ``aionotify`` was evaluated but not available in the dev
environment; ``watchfiles`` is a mature, well-maintained alternative.

Protocol
--------
Incoming::

    {"req_id": 9, "op": "watch_start",
     "args": {"paths": ["rel/path", "rel/glob/*"], "events": ["modify","delete"]}}

Outgoing (streaming)::

    {"req_id": 9, "event": "watch_open"}
    {"req_id": 9, "event": "change", "path": "...", "mtime": ..., "size": ...}
    ...
    {"req_id": 9, "event": "watch_closed"}   ← on cancel or WS close

Cancel::

    {"req_id": 10, "op": "watch_cancel", "args": {"target_req_id": 9}}
    ← {"req_id": 9, "event": "watch_closed"}

Each subscription runs in its own asyncio Task.  ``watch_cancel`` looks up
the subscription by ``target_req_id`` and cancels its task.
"""

from __future__ import annotations

import asyncio
import fnmatch
import glob
import logging
import os
import pathlib
import threading
from collections.abc import Callable, Coroutine
from typing import Any

import anyio.to_thread
import watchfiles.main as _wf
from watchfiles import Change

from primer_runtime.ops import OpError, _resolve_safe
from primer_runtime.paths import to_native, to_wire
from primer_runtime.poll import PollWatcher, polling_requested
from primer_runtime.protocol import ErrorCode, Event, serialize

log = logging.getLogger(__name__)

# Lower debounce so events arrive quickly (default is 1600 ms which is too
# slow for the <200 ms test budget).
_DEBOUNCE_MS = 50
# awatch's defaults: how often the watch thread checks its stop event, and how long one wait for changes lasts.
_STEP_MS = 50
_RUST_TIMEOUT_MS = 5_000

# Map protocol event-name strings to watchfiles Change enum members.
_CHANGE_MAP: dict[str, Change] = {
    "create": Change.added,
    "modify": Change.modified,
    "delete": Change.deleted,
    "move": Change.added,  # watchfiles treats renames as added + deleted
}

# All watchfiles change types.
_ALL_CHANGES: frozenset[Change] = frozenset(Change)



def _build_watcher(watch_dirs: list[str]) -> Any:
    """The recursive watcher ``awatch`` builds, with awatch's defaults (its ``WATCHFILES_*`` variables included).

    When ``WATCHFILES_FORCE_POLLING`` is set, a poller that walks with ``os.scandir`` and never follows a link is
    used instead of watchfiles' own: its poller follows directory links, and one link to a folder it may not read
    ends the whole watch (the ignore setting does not help). Set it for folders on file systems that give no change
    events. With this poller a change seen only through a link is not reported, and ``WATCHFILES_POLL_DELAY_MS`` is
    not read.
    """
    if polling_requested():
        return PollWatcher(watch_dirs)
    # shortcut: watchfiles internals (what awatch itself calls), so the build can run off the loop; re-check them on a
    # watchfiles upgrade.
    return _wf.RustNotify(
        watch_dirs,
        _wf._default_debug(None),
        _wf._default_force_polling(None),
        _wf._default_poll_delay_ms(300),
        True,
        _wf._default_ignore_permission_denied(None),
    )


# ---------------------------------------------------------------------------
# Subscription registry
# ---------------------------------------------------------------------------


class WatchRegistry:
    """Per-connection registry that maps req_id → running subscription task."""

    def __init__(self) -> None:
        self._subs: dict[int, asyncio.Task[None]] = {}

    def add(self, req_id: int, task: asyncio.Task[None]) -> None:
        self._subs[req_id] = task

    def cancel(self, req_id: int) -> bool:
        """Cancel and remove the subscription for *req_id*.

        Returns ``True`` if the subscription existed, ``False`` otherwise.
        """
        task = self._subs.pop(req_id, None)
        if task is None:
            return False
        task.cancel()
        return True

    def cancel_all(self) -> None:
        """Cancel all active subscriptions (called on WS close)."""
        for task in list(self._subs.values()):
            task.cancel()
        self._subs.clear()


# ---------------------------------------------------------------------------
# Path resolution helpers
# ---------------------------------------------------------------------------


def _resolve_watch_paths(
    raw_patterns: list[str],
    workspace_root: str,
) -> tuple[list[str], list[str]]:
    """Expand glob patterns (relative to *workspace_root*) to real paths.

    Returns a pair ``(watch_dirs, raw_patterns_resolved)`` where:
    - ``watch_dirs``  — unique parent dirs to pass to ``awatch``
    - ``raw_patterns_resolved``  — the patterns with workspace_root prepended
      (used for post-filtering events by path)

    Raises :class:`~ops.OpError` with ``EACCES`` if any pattern escapes the
    workspace root.
    """
    root = pathlib.Path(workspace_root).resolve()
    watch_dirs: set[str] = set()
    resolved_patterns: list[str] = []

    for pattern in raw_patterns:
        # Safety: resolve the non-glob prefix to check it stays inside root.
        # For a glob like "foo/*/bar.txt" we check the anchor "foo/".
        anchor = _glob_anchor(pattern)
        _resolve_safe(anchor or ".", workspace_root)  # raises EACCES if unsafe

        # Build full pattern rooted at workspace_root
        native = to_native(pattern)
        full_pattern = native if os.path.isabs(native) else str(root / native)
        resolved_patterns.append(full_pattern)

        # Collect watch dirs (resolve any existing matches so far). A match
        # that IS a directory is watched itself; a file match watches its
        # parent. Watching the parent of a directory match was how the
        # default pattern "." escaped to the FILESYSTEM ROOT: root/"." is
        # the workspace root, whose parent is "/" - and awatch("/") builds
        # a recursive watch of the entire container (/proc included)
        # synchronously on the event loop, wedging the server at 100% CPU.
        expanded = glob.glob(full_pattern, recursive=True)
        if expanded:
            for p in expanded:
                match = pathlib.Path(p)
                watch_dirs.add(str(match if match.is_dir() else match.parent))
        else:
            # Pattern points to something that doesn't exist yet; watch the
            # deepest existing ancestor.
            watch_dirs.add(str(_deepest_existing(pathlib.Path(full_pattern).parent, root)))

    # Belt-and-braces: never watch anything above the workspace root.
    # _resolve_safe guards pattern ESCAPES, but a computed dir (a parent
    # of a match) could still land outside; clamp those to the root.
    clamped: list[str] = []
    for d in watch_dirs:
        resolved = pathlib.Path(d).resolve()
        if resolved == root or root in resolved.parents:
            clamped.append(str(resolved))
        else:
            clamped.append(str(root))
    return sorted(set(clamped)), resolved_patterns


def _glob_anchor(pattern: str) -> str:
    """Return the leading non-glob portion of *pattern* (without trailing /)."""
    parts = pathlib.PurePosixPath(pattern).parts
    anchor_parts = []
    for part in parts:
        if any(c in part for c in ("*", "?", "[")):
            break
        anchor_parts.append(part)
    return str(pathlib.PurePosixPath(*anchor_parts)) if anchor_parts else ""


def _deepest_existing(path: pathlib.Path, root: pathlib.Path) -> pathlib.Path:
    """Walk up from *path* until we find an existing directory, but stop at *root*."""
    current = path
    while current != root.parent:
        if current.exists():
            return current
        current = current.parent
        if current == root.parent:
            return root
    return root


# ---------------------------------------------------------------------------
# Event-mask helpers
# ---------------------------------------------------------------------------


def _build_change_mask(event_names: list[str] | None) -> frozenset[Change]:
    """Convert a list of protocol event names to a ``frozenset[Change]``."""
    if not event_names:
        return _ALL_CHANGES
    mask: set[Change] = set()
    for name in event_names:
        change = _CHANGE_MAP.get(name)
        if change is not None:
            mask.add(change)
    return frozenset(mask) if mask else _ALL_CHANGES


# ---------------------------------------------------------------------------
# Watch subscription coroutine
# ---------------------------------------------------------------------------


async def _run_subscription(
    req_id: int,
    raw_patterns: list[str],
    change_mask: frozenset[Change],
    workspace_root: str,
    send: Callable[[str], Coroutine[Any, Any, None]],
) -> None:
    """Async task body: watch paths and push change events until cancelled.

    ``send`` is an async callable (typically ``ws.send_str``) that accepts a
    serialised JSON frame.
    """
    root = pathlib.Path(workspace_root).resolve()

    try:
        watch_dirs, resolved_patterns = _resolve_watch_paths(raw_patterns, workspace_root)
    except OpError as exc:
        err_event = Event(
            req_id=req_id,
            event="watch_error",
            data={"code": exc.code, "message": exc.message},
        )
        await send(serialize(err_event))
        return

    if not watch_dirs:
        watch_dirs = [str(root)]

    # Built off the loop (GI-9): the recursive watch walks the whole tree, directory links included, and a link to a big
    # tree stalled every connection of the runtime while awatch built it on the loop.
    try:
        watcher = await asyncio.to_thread(_build_watcher, watch_dirs)
    except asyncio.CancelledError:  # cancelled while it was built: closed like any cancelled watch
        await send(serialize(Event(req_id=req_id, event="watch_closed")))
        return
    except Exception as exc:  # noqa: BLE001 - an inotify limit, a directory removed since it was resolved
        log.warning("watch setup failed for req_id=%d: %s", req_id, exc)
        await send(serialize(Event(
            req_id=req_id,
            event="watch_error",
            data={"code": ErrorCode.EINTERNAL, "message": f"watch setup failed: {exc}"},
        )))
        await send(serialize(Event(req_id=req_id, event="watch_closed")))
        return

    # Announced once the watch is armed, so a change made after it is never missed.
    await send(serialize(Event(req_id=req_id, event="watch_open")))

    stop = threading.Event()
    try:
        with watcher:
            try:
                while True:
                    # Driven the way awatch drives it: one wait in a worker thread at a time.
                    raw = await anyio.to_thread.run_sync(watcher.watch, _DEBOUNCE_MS, _STEP_MS, _RUST_TIMEOUT_MS, stop)
                    if not isinstance(raw, set):
                        continue  # "timeout": no change in this wait
                    for raw_change, changed_path in raw:
                        change_type = Change(raw_change)
                        # Apply event-mask filter
                        if change_type not in change_mask:
                            continue

                        # Apply pattern filter: at least one pattern must match
                        if not _matches_any(changed_path, resolved_patterns):
                            continue

                        # A change behind a directory link that leaves the workspace is not the workspace's (GI-9).
                        if not pathlib.Path(os.path.realpath(changed_path)).is_relative_to(root):
                            continue

                        # Build the change event
                        try:
                            st = os.stat(changed_path)
                            mtime: float | None = st.st_mtime
                            size: int | None = st.st_size
                        except OSError:
                            mtime = None
                            size = None

                        change_event = Event(
                            req_id=req_id,
                            event="change",
                            data={
                                "path": to_wire(changed_path),
                                "mtime": mtime,
                                "size": size,
                            },
                        )
                        await send(serialize(change_event))
            finally:
                stop.set()  # the watch thread returns within a step; set before the watcher is closed

    except asyncio.CancelledError:
        # Normal cancellation path — fall through to watch_closed
        pass
    except Exception:
        log.exception("Unexpected error in watch subscription req_id=%d", req_id)

    # Always emit watch_closed when the task ends
    await send(serialize(Event(req_id=req_id, event="watch_closed")))


def _matches_any(path: str, patterns: list[str]) -> bool:
    """Return True if *path* matches at least one glob *pattern*."""
    for pattern in patterns:
        if fnmatch.fnmatch(path, pattern):
            return True
        # Also match if path is directly inside a watched dir (pattern ends with /*)
        # or if the pattern has no glob chars (exact watch on a specific file or dir)
        if not any(c in pattern for c in ("*", "?", "[")):
            # Exact path or prefix match: accept if path == pattern
            # or path is inside the pattern as a dir
            name, exact = os.path.normcase(path), os.path.normcase(pattern)  # Windows: any case, either slash
            if name == exact or name.startswith(exact.rstrip(os.sep) + os.sep):
                return True
    return False


# ---------------------------------------------------------------------------
# Public helpers called from server.py
# ---------------------------------------------------------------------------


def start_watch(
    req_id: int,
    args: dict[str, Any],
    workspace_root: str,
    send: Callable[[str], Coroutine[Any, Any, None]],
    registry: WatchRegistry,
) -> None:
    """Spawn a subscription task for a ``watch_start`` op.

    The task is registered in *registry* under *req_id*.  Call
    :func:`cancel_watch` (or ``registry.cancel``) to stop it.
    """
    raw_patterns: list[str] = args.get("paths") or ["."]
    event_names: list[str] | None = args.get("events")
    change_mask = _build_change_mask(event_names)

    task = asyncio.create_task(
        _run_subscription(req_id, raw_patterns, change_mask, workspace_root, send),
        name=f"watch:{req_id}",
    )
    registry.add(req_id, task)


def cancel_watch(
    target_req_id: int,
    registry: WatchRegistry,
) -> bool:
    """Cancel the subscription identified by *target_req_id*.

    Returns ``True`` if a subscription was found and cancelled.  The
    subscription task will emit a ``watch_closed`` event before it exits.
    """
    return registry.cancel(target_req_id)
