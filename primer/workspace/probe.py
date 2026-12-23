"""Workspace health-probe task.

Lives in the API process, ticks every ~30s, pings each ``pending`` /
``running`` / ``failed`` workspace's runtime (a ``terminating`` one is
being deleted and is skipped, unless its mark has gone stale: see
``_fail_a_stale_mark``), and moves ``phase``: the first good ping
promotes a new workspace (``pending`` -> ``running``; every create door
writes ``pending``), three misses in a row fail a ``pending`` or a
``running`` one (-> ``failed``, its open sessions ended
``workspace_lost``), and three hits in a row bring a ``failed`` one back
(-> ``running``). Writes its own fields back to the persisted
:class:`primer.model.workspace.Workspace` row in one field-scoped write.
Waits one interval before its first tick (see ``start_delay_seconds``) so a
freshly-started process doesn't count its own boot-time settling as misses.

Owned by the API lifespan; uses the :class:`WorkspaceRegistry` to resolve
live workspace handles. The registry stays a pure cache — the probe
owns the per-id streak counters here so the registry doesn't need to
track health.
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
#: How many workspaces' pings run at once within one tick (review 5.7). A dead workspace's ping takes the full per-ping
#: bound, and a serial loop multiplies that cost by the page's size, so one tick can outrun its own interval. Kept small:
#: a ping may hold a live handle and re-attach (waiting on a k8s pod), and every probe then patches its row, so a larger
#: fan-out mostly queues more in-flight storage writes behind each other.
_PROBE_CONCURRENCY = 8
#: The least time one workspace's ping gets, whatever the interval (the bound is the interval, at least this): a test-sized
#: interval must not turn a real answer into a miss.
_MIN_PING_TIMEOUT_S = 5.0
#: How long a destroy's ``terminating`` mark may stand before the probe takes it for a destroy that died with its process
#: (review W52). Far above any real teardown, which is a few API calls or one directory removal.
_TERMINATING_STALE_AFTER = timedelta(minutes=15)


def unfinished_delete_reason(cause: str) -> str:
    """The ``failure_reason`` of a workspace whose delete did not finish: a destroy that failed, or one whose mark went stale."""
    return f"the delete did not finish ({cause}); the runtime may be partly torn down: delete it again"


class WorkspaceProbeTask:
    """Background loop that drives workspace ``phase`` transitions.

    Wired up by the API lifespan handler. Construct with a
    :class:`StorageProvider` (to read/write :class:`Workspace` rows) and
    a :class:`WorkspaceRegistry` (to resolve live workspace handles for
    ``ping``). Call :meth:`start` to run the loop and :meth:`stop` to
    request shutdown — :meth:`start` returns once the loop observes the
    stop flag.
    """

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
        # Called with the id of each workspace on a REMOTE provider that answered its ping: what was paused while it
        # could not be used can go on (a machine that stayed connected through a Docker restart never reconnects).
        self._on_remote_answered = on_remote_answered
        self._remote_provider_ids: frozenset[str] = frozenset()
        self._registry = registry
        self._interval = interval_seconds
        # A freshly-started process (e.g. the replacement pod in a rolling
        # deploy) begins every workspace at a clean 0-miss streak (the
        # counters below are in-process, not persisted) and would otherwise
        # start ticking immediately — racing ahead of the app's own startup
        # (session recovery, registries settling) and the workspace
        # runtime's own readiness. A boot-time grace delay before the first
        # tick keeps that race from being counted as real misses (01a0533c,
        # live SEV: a rollout's booting pod struck out its own healthy
        # workspace before the app had finished settling). Defaults to one
        # full interval.
        self._start_delay = (
            interval_seconds if start_delay_seconds is None else start_delay_seconds
        )
        self._miss_counts: dict[str, int] = defaultdict(int)
        self._hit_counts: dict[str, int] = defaultdict(int)
        self._stop_event = asyncio.Event()
        # How many workspace rows (any phase) sit on a local provider, as of the last tick; None until the first
        # one. /v1/health reads in-process state only, so the count is kept here, where the database is already
        # read on a timer, instead of being fetched per request (ticket 01a1072f).
        self.local_workspace_count: int | None = None

    async def start(self) -> None:
        """Run the probe loop until :meth:`stop` is called.

        Waits ``start_delay_seconds`` before the first tick — see the
        docstring on ``__init__`` for why.
        """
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
        """One probe pass: ping every pending / running / failed workspace.

        Iterates pages of :class:`Workspace` rows, skips terminating
        rows (which are being destroyed; a stale mark is failed), pings the rest via the
        registry, updates streak counters, and writes the new state
        back to storage.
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
        """Every provider's kind by id, or None when they could not be listed (the census keeps its last value then,
        and no remote workspace is resumed this tick; a failed listing must never break the probe's real job)."""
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
        """Ping one page's rows concurrently under a :data:`_PROBE_CONCURRENCY` bound (review 5.7).

        A workspace whose runtime cannot be reached takes the full per-ping bound, and a serial loop made that cost grow
        with the page's size: ten dead workspaces meant ten consecutive full-timeout pings before the next row was even
        reached. The gather bounds the fan-out (see the constant); ``_probe_one`` contains its own errors, so one
        refusing row cannot take the page down.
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
        """Fail a ``terminating`` row whose mark is older than :data:`_TERMINATING_STALE_AFTER` (review W52).

        A destroy whose process died left the mark, which nothing else ever moves. The row is failed with the words a failed
        destroy uses and its open sessions are ended, as on every move to ``failed``; asking for the delete again finishes it.
        A mark with no time (written before the field existed) or a fresh one is left alone. The write is fenced on the mark
        as read, so a destroy that marked the row again since is not touched.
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
        fail_reason: str | None = None
        # Each ping is bounded (review W1): a runtime that cannot be reached kept ``ping`` waiting for a reconnect that never came, and
        # with it the whole tick, so no other workspace was probed again. The bound covers resolving the handle too (a re-attach).
        timeout = max(self._interval, _MIN_PING_TIMEOUT_S)
        try:
            async with asyncio.timeout(timeout):
                handle = await self._registry.get_workspace(ws.id)
                ok = bool(await handle.ping())
        except WorkspaceRefusedError:
            # The deployment refuses this workspace's provider (a local one where the topology forbids it,
            # ticket 01a1072f). The workspace is intact, so this is neither a hit nor a miss: counting it would
            # flip the row to failed and end every open session on it workspace_lost, which is permanent.
            # Leave the row as it is. Its misses are forgotten, so those from before and after an outage do not add up.
            self._miss_counts.pop(ws.id, None)
            return
        except TimeoutError:
            fail_reason = f"the runtime did not answer within {timeout:g}s"
        except Exception as exc:  # noqa: BLE001 -- treat as a miss
            fail_reason = f"{type(exc).__name__}: {exc}"

        if ok and ws.provider_id in self._remote_provider_ids:
            await self._tell_remote_answered(ws.id)

        now = datetime.now(timezone.utc)
        updates: dict[str, Any] = {"last_probe_at": now, "last_probe_ok": ok}

        if ws.phase in ("pending", "running"):
            # A pending workspace counts misses as a running one does (lead ruling, round 2 of #917): one whose runtime died before its
            # first good probe is failed after three misses, its sessions ended, instead of staying pending for ever. One good ping is
            # enough to promote it: the workspace is already materialised, the probe just had not seen it answer.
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

        # ONE field-scoped write of the probe's own fields, fenced on the row this verdict was made from (ticket 01a16d72 ruling 3; round 2
        # of #917, item 5). The ping can take a while, and a whole-document write of the row as listed put back whatever changed meanwhile:
        # the ``terminating`` mark of a destroy that had started (so a reader saw the delete as ``running`` again), the ``failed`` and
        # ``failure_reason`` a failed destroy leaves, a rename. The fence is the phase, the ``failure_reason`` and the ``last_probe_at`` as
        # read, in their stored spelling (``raw_generation``): a destroy that marked the row ``terminating`` and failed leaves the phase it
        # read (``failed``) but not the reason, and a probe in another process that wrote a newer result moved ``last_probe_at``, so an older
        # verdict never lands over a newer one. When the row moved, the verdict is about a row that is no longer there: it is dropped, and
        # the next tick judges the row as it is then. ``patch_if_checked`` reports a refusal the fresh row would not explain (drift).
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

        # When the workspace transitions to failed, reconcile any
        # session row still pointing at it — without this sweep, RUNNING
        # / CREATED / WAITING / PAUSED sessions on a dead workspace are
        # orphaned forever (worker can never re-attach to the runtime,
        # so the row never reaches ENDED on its own).
        if updates.get("phase") == "failed":
            await reconcile_sessions_to_workspace_lost(self._sp, ws.id)


__all__ = ["WorkspaceProbeTask", "unfinished_delete_reason"]
