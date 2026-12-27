"""File-watcher backend for the ``watch_files`` yielding tool.

``EventDrivenWatcher`` consumes push events from a :class:`~primer.bus.ws_watch_probe.WatchProbe` and fires
``on_change`` with a coalesced batch of changes. ``WatcherManager`` scans the scheduler for ``watch:*`` parks, starts
one watcher per park and publishes each burst on the event bus under the park's key.

Probes come from a ``workspace_id -> WatchProbe | None`` resolver: a
:class:`~primer.bus.host_inotify_probe.HostInotifyProbe` for local workspaces, a
:class:`~primer.bus.ws_watch_probe.WSWatchProbe` for container or k8s ones.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from primer.bus.scheduler_tasks import _BackgroundTask, _iter_waits
from primer.bus.ws_watch_probe import Change, WatchProbe
from primer.int.coordinator import ROLE_WATCHER_MANAGER
from primer.int.event_bus import EventBus

if TYPE_CHECKING:
    from primer.int.sandbox import Sandbox
    from primer.scheduler.in_memory import InMemoryScheduler
    from primer.scheduler.postgres import PostgresScheduler


logger = logging.getLogger(__name__)


DEFAULT_POLL_INTERVAL_SECONDS = 0.5
DEFAULT_SCAN_INTERVAL_SECONDS = 2.0
DEFAULT_BATCH_WINDOW_MS = 250

# Event type normalisation: new probes use present-tense verbs;
# the bus payload uses past tense for backward compatibility.
_EVENT_TYPE_MAP: dict[str, str] = {
    "modify": "modified",
    "create": "created",
    "delete": "deleted",
    # Pass through already-normalised values unchanged.
    "modified": "modified",
    "created": "created",
    "deleted": "deleted",
}


def _normalise_event_type(event_type: str) -> str:
    return _EVENT_TYPE_MAP.get(event_type, event_type)


def _change_to_dict(change: Change) -> dict:
    """Convert a :class:`~primer.bus.ws_watch_probe.Change` to the bus payload dict."""
    return {
        "path": change.path,
        "event_type": _normalise_event_type(change.event_type),
        "mtime_after": (
            datetime.fromtimestamp(change.mtime, tz=timezone.utc).isoformat()
            if change.mtime is not None
            else None
        ),
    }




class EventDrivenWatcher:
    """Event-driven watcher for a fixed list of workspace-relative paths, backend-agnostic over any :class:`WatchProbe`.

    On the first change it waits ``batch_window_ms`` milliseconds, collects the interim changes, then fires
    ``on_change`` once with the batch; later changes to the same path within the window overwrite earlier ones
    (last-writer wins). ``start()`` and ``stop()`` are idempotent.
    """

    def __init__(
        self,
        *,
        probe: WatchProbe,
        paths: list[str],
        on_change: Callable[[list[dict]], Awaitable[None]],
        batch_window_ms: int = DEFAULT_BATCH_WINDOW_MS,
    ) -> None:
        self._probe = probe
        self._paths = list(paths)
        self._batch_window_ms = batch_window_ms
        self._on_change = on_change
        self._task: asyncio.Task | None = None
        self._stopping = False

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run(), name=f"watch-files:{','.join(self._paths[:3])}",
        )

    def is_alive(self) -> bool:
        """True while the run task exists and has not ended.

        A probe stream that dies (a runtime websocket drop) ends the task quietly; the manager must not let that stale
        task block a restart.
        """
        return self._task is not None and not self._task.done()

    async def stop(self) -> None:
        self._stopping = True
        task = self._task
        if task is None:
            return
        self._task = None
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    async def _run(self) -> None:
        # Accumulated pending changes: path → dict (last-writer wins).
        pending: dict[str, dict] = {}
        flush_task: asyncio.Task | None = None

        async def _flush_after_window() -> None:
            try:
                await asyncio.sleep(self._batch_window_ms / 1000.0)
            except asyncio.CancelledError:
                return
            if pending:
                batch = list(pending.values())
                pending.clear()
                try:
                    await self._on_change(batch)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("watch-files: on_change callback raised: %s", exc)

        try:
            async for change in self._probe.watch(self._paths):
                if self._stopping:
                    break
                d = _change_to_dict(change)
                pending[change.path] = d
                # Arm the flush timer once (the first change in a burst).
                if flush_task is None or flush_task.done():
                    flush_task = asyncio.create_task(_flush_after_window())
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("watch-files: probe.watch raised: %s", exc)
        finally:
            # Drain any remaining flush timer.
            if flush_task is not None and not flush_task.done():
                flush_task.cancel()
                try:
                    await flush_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass




WorkspaceProbeResolver = Callable[[str], Awaitable["WatchProbe | None"]]

# Keep the old name available for any external code that may reference it.
WorkspaceRootResolver = WorkspaceProbeResolver


class WatcherManager(_BackgroundTask):
    """Lifecycle owner for :class:`EventDrivenWatcher` instances.

    Each scan: ask the scheduler for ``watch:*`` parks, start watchers for new ones, stop the rest. A watcher that fires
    publishes the change batch on the event bus under the wait's key; the bus listener flips the row to resumable and
    the worker resumes the turn.
    """

    role = ROLE_WATCHER_MANAGER

    def __init__(
        self,
        *,
        bus: EventBus,
        scheduler,
        workspace_root_resolver: WorkspaceProbeResolver,
        scan_interval_seconds: float = DEFAULT_SCAN_INTERVAL_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        storage_provider=None,
    ) -> None:
        super().__init__(name="yield-watcher-manager")
        self._bus = bus
        self._scheduler = scheduler
        self._sp = storage_provider
        self._resolve = workspace_root_resolver
        self._scan = scan_interval_seconds
        # Kept for API compatibility and not used: the probes are push-based.
        self._poll = poll_interval_seconds
        # event_key → live watcher
        self._watchers: dict[str, EventDrivenWatcher] = {}
        # Keys logged as not watchable: a watch has no time limit, so it is said once, not on every scan.
        self._skipped: set[str] = set()

    async def stop(self) -> None:
        await super().stop()
        for w in list(self._watchers.values()):
            try:
                await w.stop()
            except Exception:  # noqa: BLE001
                logger.exception("watcher.stop failed during manager teardown")
        self._watchers.clear()

    def active_watchers(self) -> set[str]:
        """Set of event_keys whose watchers are currently running."""
        return set(self._watchers.keys())

    async def _run(self) -> None:
        try:
            while not self._stopping:
                try:
                    await self._scan_once()
                except Exception as exc:  # noqa: BLE001
                    logger.exception(
                        "yield-watcher-manager: scan failed: %s", exc,
                    )
                try:
                    await asyncio.sleep(self._scan)
                except asyncio.CancelledError:
                    break
        finally:
            # The supervisor cancels _run when the lease is lost (and stop() on shutdown): watchers must not run on the
            # old leader.
            for w in list(self._watchers.values()):
                try:
                    await w.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("watcher.stop failed during manager teardown")
            self._watchers.clear()

    async def _scan_once(self) -> None:
        active_parks = await _find_active_watch_parks(self._scheduler)
        # A detached watch_files call stores a WAIT, not a park: the manager watches its paths too.
        descriptors = [*active_parks, *await _find_active_watch_waits(self._sp)]
        # Start watchers for new parks
        seen_keys: set[str] = set()
        for park in descriptors:
            seen_keys.add(park["event_key"])
            watcher = self._watchers.get(park["event_key"])
            if watcher is not None:
                if watcher.is_alive():
                    continue
                # The task ended on its own (probe error or stream end): a plain membership check would skip the key
                # forever, so restart it.
                await self._stop_watcher(park["event_key"])
            await self._start_watcher(park)
        self._skipped &= seen_keys
        # Stop watchers for parks that have disappeared / flipped.
        stale = set(self._watchers.keys()) - seen_keys
        for key in stale:
            await self._stop_watcher(key)

    def _skip(self, event_key: str, reason: str) -> None:
        if event_key not in self._skipped:
            logger.warning("watcher-manager: not watching for %s: %s", event_key, reason)
            self._skipped.add(event_key)

    async def _start_watcher(self, park: dict) -> None:
        event_key: str = park["event_key"]
        workspace_id: str | None = park.get("workspace_id")
        if workspace_id is None:
            self._skip(event_key, "it names no workspace")
            return
        probe = await self._resolve(workspace_id)
        if probe is None:
            self._skip(event_key, f"workspace {workspace_id} cannot be watched now")
            return
        paths = park.get("paths") or []
        if not paths:
            self._skip(event_key, "it names no paths")
            return
        self._skipped.discard(event_key)
        batch_window_ms = int(park.get("batch_window_ms") or DEFAULT_BATCH_WINDOW_MS)

        # Bind event_key into the on_change closure so the publish
        # path doesn't have to reverse-lookup the watcher.
        async def on_change(changes: list[dict], _key=event_key) -> None:
            if self._sp is not None:
                from primer.events.wake import emit_session_wake

                await emit_session_wake(
                    self._sp, self._bus, _key, {"changes": changes},
                )
            else:
                await self._bus.publish(_key, {"changes": changes})

        watcher = EventDrivenWatcher(
            probe=probe,
            paths=paths,
            batch_window_ms=batch_window_ms,
            on_change=on_change,
        )
        watcher.start()
        self._watchers[event_key] = watcher
        logger.info(
            "watcher-manager: started watcher for %s (paths=%s)",
            event_key, paths,
        )

    async def _stop_watcher(self, event_key: str) -> None:
        watcher = self._watchers.pop(event_key, None)
        if watcher is None:
            return
        try:
            await watcher.stop()
        except Exception:  # noqa: BLE001
            logger.exception(
                "watcher-manager: watcher.stop failed for %s", event_key,
            )
        logger.info("watcher-manager: stopped watcher for %s", event_key)




async def _find_active_watch_parks(scheduler) -> list[dict]:
    """Return descriptors (``event_key``, ``workspace_id``, ``paths``, ``batch_window_ms``) for each open
    ``watch:*`` wait of a parked session, its park's own or one of its tool jobs'.

    A park of its own is read in ``parked`` state only: once a row flips to ``resumable`` the manager drops the watcher (the resume rebuilds
    it if the worker re-parks).
    """
    # Parks live in session storage on every backend (the in-memory scheduler keeps none of its own), so one paged read serves both.
    return [_extract_park_dict(*wait) async for wait in _iter_waits(scheduler, "watch:")]


def _extract_park_dict(sess, event_key: str, meta: dict) -> dict:
    """The watch descriptor of one open wait of ``sess``."""
    return {
        "event_key": event_key,
        "workspace_id": sess.workspace_id,
        "paths": list(meta.get("paths") or []),
        "batch_window_ms": int(
            meta.get("batch_window_ms") or DEFAULT_BATCH_WINDOW_MS
        ),
    }


async def _find_active_watch_waits(storage_provider) -> list[dict]:
    """Return descriptors for the WAITING waits on ``watch:`` keys, in the shape :func:`_extract_park_dict` returns for
    parks.

    A provider without storage has no waits to find.
    """
    if storage_provider is None:
        return []
    from primer.session.waits import find_waits

    out: list[dict] = []
    for wait in await find_waits(storage_provider, key_prefix="watch:"):
        meta = wait.resume_metadata or {}
        out.append({
            "event_key": wait.event_keys[0],
            "workspace_id": wait.workspace_id,
            "paths": list(meta.get("paths") or []),
            "batch_window_ms": int(
                meta.get("batch_window_ms") or DEFAULT_BATCH_WINDOW_MS
            ),
        })
    return out


__all__ = [
    "DEFAULT_BATCH_WINDOW_MS",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_SCAN_INTERVAL_SECONDS",
    "EventDrivenWatcher",
    "WatcherManager",
    "WorkspaceProbeResolver",
    "WorkspaceRootResolver",
]
