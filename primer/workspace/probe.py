"""The workspace health probe: an API-process task that pings each ``pending``, ``running`` or ``failed`` workspace
about every 30s and moves its ``phase``.

One good ping promotes ``pending``; three misses in a row fail a ``pending`` or ``running`` one; three hits bring a
``failed`` one back; a stale ``terminating`` mark is failed. The sessions of a failed workspace end ``workspace_lost``
only once its container or pod is gone: while it just does not answer they stay, and a running turn waits for it. The
first tick waits one interval. The probe keeps the streak counters.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from pydantic_core import to_jsonable_python

from primer.model.except_ import NotFoundError
from primer.model.storage import OffsetPage
from primer.storage import raw_generation
from primer.storage.cas import patch_if_checked
from primer.model.workspace import Workspace as WorkspaceRow
from primer.model.workspace import WorkspaceProvider, WorkspaceProviderType
from primer.model.workspace_refusal import WorkspaceRefusedError
from primer.workspace.session_reconcile import reconcile_sessions_to_workspace_lost


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


_FAILS_BEFORE_FAILED = 3
_HITS_BEFORE_RUNNING = 3
_LIST_PAGE_SIZE = 200
#: Pings at once in one tick: a dead workspace takes the full bound, so serial pings could outrun the interval. Kept
#: small, as every probe then writes its row.
_PROBE_CONCURRENCY = 8
#: The least time one workspace's ping gets, whatever the interval (the bound is the interval, at least this): a test-sized
#: interval must not turn a real answer into a miss.
_MIN_PING_TIMEOUT_S = 5.0
#: A ``terminating`` mark older than this is a destroy that died with its process (far above any real teardown).
_TERMINATING_STALE_AFTER = timedelta(minutes=15)


def unfinished_delete_reason(cause: str) -> str:
    """The ``failure_reason`` of a workspace whose delete did not finish: a destroy that failed, or one whose mark went stale."""
    return f"the delete did not finish ({cause}); the runtime may be partly torn down: delete it again"


class WorkspaceProbeTask:
    """The loop that drives ``phase`` transitions; :meth:`start` runs it until :meth:`stop`."""

    def __init__(
        self,
        *,
        storage_provider: "StorageProvider",
        registry: "WorkspaceRegistry",
        interval_seconds: float = 30.0,
        start_delay_seconds: float | None = None,
        on_remote_answered: "Callable[[str], Awaitable[object]] | None" = None,
    ) -> None:
        self._sp = storage_provider
        # Called for each REMOTE workspace that answered, so what was paused can go on (a connected machine never
        # reconnects).
        self._on_remote_answered = on_remote_answered
        self._remote_provider_ids: frozenset[str] = frozenset()
        self._registry = registry
        self._interval = interval_seconds
        # A grace delay (one interval by default) before the first tick, so boot-time settling is not counted as misses
        # and does not fail healthy workspaces.
        self._start_delay = (
            interval_seconds if start_delay_seconds is None else start_delay_seconds
        )
        self._miss_counts: dict[str, int] = defaultdict(int)
        self._hit_counts: dict[str, int] = defaultdict(int)
        self._stop_event = asyncio.Event()
        # Local-provider rows at the last tick (None until then), kept for /v1/health, which reads only in-process
        # state.
        self.local_workspace_count: int | None = None

    async def start(self) -> None:
        """Run the probe loop until :meth:`stop`, after ``start_delay_seconds``."""
        if self._start_delay > 0:
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._start_delay
                )
            except TimeoutError:
                pass
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 -- never break the loop
                logger.exception("workspace probe tick failed")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval
                )
            except TimeoutError:
                pass

    def stop(self) -> None:
        """Signal the probe loop to exit at its next checkpoint."""
        self._stop_event.set()

    async def tick(self) -> None:
        """One pass: ping every pending, running or failed workspace (a stale ``terminating`` mark is failed) and write
        back.
        """
        storage = self._sp.get_storage(WorkspaceRow)
        kinds = await self._provider_kinds()
        local_provider_ids = None if kinds is None else {i for i, k in kinds.items() if k == WorkspaceProviderType.LOCAL}
        self._remote_provider_ids = frozenset(
            i for i, k in (kinds or {}).items() if k == WorkspaceProviderType.REMOTE
        )
        local_count = 0

        offset = 0
        while True:
            page = await storage.list(
                OffsetPage(offset=offset, length=_LIST_PAGE_SIZE)
            )
            items = list(page.items)
            to_probe: list[Any] = []
            for ws in items:
                if local_provider_ids is not None and ws.provider_id in local_provider_ids:
                    local_count += 1
                if ws.phase == "terminating":
                    await self._fail_a_stale_mark(storage, ws)
                    continue
                if ws.phase not in ("pending", "running", "failed"):
                    continue
                to_probe.append(ws)
            await self._probe_page(storage, to_probe)
            if len(items) < _LIST_PAGE_SIZE:
                break
            offset += _LIST_PAGE_SIZE
        if local_provider_ids is not None:
            self.local_workspace_count = local_count

    async def _provider_kinds(self) -> "dict[str, WorkspaceProviderType] | None":
        """Every provider's kind by id, or None when the listing failed (the last census stays; it must not break the
        probe).
        """
        try:
            kinds: dict[str, WorkspaceProviderType] = {}
            offset = 0
            while True:
                page = await self._sp.get_storage(WorkspaceProvider).list(
                    OffsetPage(offset=offset, length=_LIST_PAGE_SIZE)
                )
                items = list(page.items)
                kinds.update((p.id, p.provider) for p in items)
                if len(items) < _LIST_PAGE_SIZE:
                    return kinds
                offset += _LIST_PAGE_SIZE
        except Exception:  # noqa: BLE001 -- best-effort census
            logger.warning("workspace probe: could not list the workspace providers for the census", exc_info=True)
            return None

    async def _probe_page(self, storage: Any, rows: list[Any]) -> None:
        """Ping one page under :data:`_PROBE_CONCURRENCY`; ``_probe_one`` contains its errors, so one row cannot fail
        the page.
        """
        if not rows:
            return
        semaphore = asyncio.Semaphore(_PROBE_CONCURRENCY)

        async def _bounded(row: Any) -> None:
            async with semaphore:
                await self._probe_one(storage, row)

        await asyncio.gather(*(_bounded(row) for row in rows))

    async def _tell_remote_answered(self, workspace_id: str) -> None:
        if self._on_remote_answered is None:
            return
        try:
            await self._on_remote_answered(workspace_id)
        except Exception as exc:  # noqa: BLE001 -- the workspace answered: this is not a miss
            logger.warning("workspace probe: could not resume the sessions of %s: %s", workspace_id, exc, exc_info=True)

    async def _fail_a_stale_mark(self, storage: Any, ws: Any) -> None:
        """Fail a ``terminating`` row whose mark is older than :data:`_TERMINATING_STALE_AFTER` and end its sessions.

        A fresh or unstamped mark is left alone; the write is fenced on the mark as read.
        """
        since = getattr(ws, "terminating_since", None)
        if since is None or datetime.now(timezone.utc) - since < _TERMINATING_STALE_AFTER:
            return
        reason = unfinished_delete_reason(f"terminating since {since.isoformat()}; the process running it may have stopped")
        try:
            where = {field: [raw_generation(ws, field)] for field in ("phase", "terminating_since")}
            written = await patch_if_checked(storage, ws.id, {"phase": "failed", "failure_reason": reason}, where=where)
        except NotFoundError:
            return      # the destroy finished after all
        except Exception:  # noqa: BLE001 -- log and continue
            logger.exception("workspace probe: could not fail the stale terminating mark of %s", ws.id)
            return
        if written is not None:
            logger.warning("workspace probe: %s was terminating since %s; failed it so it can be deleted again", ws.id, since)
            await reconcile_sessions_to_workspace_lost(self._sp, ws.id)

    async def _probe_one(self, storage: Any, ws: Any) -> None:
        """Ping one workspace and update its row with the result."""
        ok = False
        gone = False
        fail_reason: str | None = None
        # Each ping, the handle resolve included, is bounded: an unreachable runtime would stop the whole tick.
        timeout = max(self._interval, _MIN_PING_TIMEOUT_S)
        try:
            async with asyncio.timeout(timeout):
                handle = await self._registry.get_workspace(ws.id)
                ok = bool(await handle.ping())
        except WorkspaceRefusedError:
            # A refused provider is neither a hit nor a miss (failing the row would end its sessions for good): forget
            # its misses.
            self._miss_counts.pop(ws.id, None)
            return
        except TimeoutError:
            fail_reason = f"the runtime did not answer within {timeout:g}s"
        except Exception as exc:  # noqa: BLE001 -- treat as a miss
            gone = isinstance(exc, NotFoundError)
            fail_reason = f"{type(exc).__name__}: {exc}"

        if ok and ws.provider_id in self._remote_provider_ids:
            await self._tell_remote_answered(ws.id)

        now = datetime.now(timezone.utc)
        updates: dict[str, Any] = {"last_probe_at": now, "last_probe_ok": ok}

        if ws.phase in ("pending", "running"):
            # A pending workspace counts misses too, or one whose runtime died first stays pending for ever.
            if ok:
                self._miss_counts.pop(ws.id, None)
                if ws.phase == "pending":
                    updates["phase"] = "running"
                    updates["failure_reason"] = None
            else:
                self._miss_counts[ws.id] += 1
                if self._miss_counts[ws.id] >= _FAILS_BEFORE_FAILED:
                    updates["phase"] = "failed"
                    updates["failure_reason"] = (
                        fail_reason or "runtime unreachable"
                    )
                    self._miss_counts.pop(ws.id, None)
        elif ws.phase == "failed":
            if ok:
                self._hit_counts[ws.id] += 1
                if self._hit_counts[ws.id] >= _HITS_BEFORE_RUNNING:
                    updates["phase"] = "running"
                    updates["failure_reason"] = None
                    self._hit_counts.pop(ws.id, None)
            else:
                self._hit_counts.pop(ws.id, None)

        # One field-scoped write, fenced on the phase, failure_reason and last_probe_at as read, so a slow ping never
        # overwrites a destroy's mark, a failure or a newer verdict; a moved row drops the verdict and the next tick
        # judges it.
        try:
            where = {field: [raw_generation(ws, field)] for field in ("phase", "failure_reason", "last_probe_at")}
            written = await patch_if_checked(storage, ws.id, to_jsonable_python(updates), where=where)
        except NotFoundError:
            return      # deleted while it was being pinged (a destroy that finished)
        except Exception:  # noqa: BLE001 -- log and continue
            logger.exception(
                "workspace probe: failed to persist update for %s", ws.id
            )
            return
        if written is None:
            logger.info("workspace probe: %s changed while it was pinged (phase %r as read); its result is dropped", ws.id, ws.phase)
            return

        # Failed and gone: end the sessions still on it, or they stay orphaned for ever (no worker can re-attach).
        if gone and updates.get("phase", ws.phase) == "failed":
            await reconcile_sessions_to_workspace_lost(self._sp, ws.id)


__all__ = ["WorkspaceProbeTask", "unfinished_delete_reason"]
