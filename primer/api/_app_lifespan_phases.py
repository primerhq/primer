"""Self-contained lifespan phases that ``_app_lifespan`` calls inline.

Each owns no teardown handle and no construct-then-backfill seam.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import UTC, datetime
from pathlib import Path

from primer.api.config import AppConfig


logger = logging.getLogger(__name__)


async def run_first_boot_bootstrap(
    config: AppConfig, storage_provider
) -> None:
    """First-boot auto-bootstrap, before serving so the reserved-id providers exist for the first request."""
    if config.auto_bootstrap:
        from primer.bootstrap.runner import BootstrapRunner
        from primer.model.provider import (
            CrossEncoderProvider,
            EmbeddingProvider,
            SemanticSearchProvider as _SSP,
        )
        from primer.model.workspace import WorkspaceProvider, WorkspaceTemplate
        _runner = BootstrapRunner(
            storage=storage_provider,
            embedder_storage=storage_provider.get_storage(EmbeddingProvider),
            ssp_storage=storage_provider.get_storage(_SSP),
            cross_encoder_storage=storage_provider.get_storage(
                CrossEncoderProvider
            ),
            workspace_provider_storage=storage_provider.get_storage(
                WorkspaceProvider
            ),
            workspace_template_storage=storage_provider.get_storage(
                WorkspaceTemplate
            ),
            root_dir=Path(config.home_dir).expanduser(),
            db_config=config.db,
            legacy_vector_store=config.legacy_vector_store,
        )
        # Every boot: run() handles the marker. A marked boot re-checks only the extra-gated rows and the pgvector row.
        first_boot = await _runner.needs_bootstrap()
        if first_boot:
            logger.info("first boot detected; running auto-bootstrap")
        _result = await _runner.run()
        logger.log(
            logging.INFO if first_boot or _result.created else logging.DEBUG,
            "auto-bootstrap complete" if first_boot else "auto-bootstrap re-checked on a marked boot",
            extra={
                "bootstrap_created": _result.created,
                "bootstrap_skipped": _result.skipped,
                "error_count": len(_result.errors),
            },
        )
        if _result.errors:
            logger.warning(
                "auto-bootstrap partial failure",
                extra={"bootstrap_errors": _result.errors},
            )
    else:
        # Warn on first boot only (marker still null).
        _state = await storage_provider.get_system_state()
        if _state.bootstrap_completed_at is None:
            logger.warning(
                "first boot detected; auto_bootstrap=False — "
                "manual provisioning required"
            )


def mark_self_repair_patches_stale(config: AppConfig) -> None:
    """Flip to stale the self-repair patches an earlier version applied, so they are never reapplied as current."""
    import os

    import primer
    from primer.diagnostics import installation, patches

    # The same helper the patch record uses at apply time, so the two cannot drift.
    running = installation.installed_version()
    store_dir = installation.data_dir(config) / "self-repair" / "patches"
    flipped = patches.PatchStore(Path(os.path.dirname(primer.__file__)), store_dir).mark_stale(running)
    if flipped:
        logger.info(
            "self-repair: marked %d recorded patch(es) stale (running version %s)",
            flipped, running,
        )


async def seed_default_object_store_provider(asp_storage) -> None:
    """Seed the reserved DB-backed object store provider; idempotent, as a concurrent boot may race the create."""
    from primer.api.registries.object_store_registry import (
        DEFAULT_OBJECT_STORE_ID,
    )
    from primer.model.provider import ObjectStoreProvider
    try:
        if await asp_storage.get(DEFAULT_OBJECT_STORE_ID) is None:
            await asp_storage.create(ObjectStoreProvider(
                id=DEFAULT_OBJECT_STORE_ID, provider="db",
            ))
            logger.info(
                "bootstrap: created reserved default object store provider (db)",
            )
    except Exception:
        logger.exception("seeding default object store provider failed")


#: How long the startup check waits for one filesystem store. A root on a mount that does not answer is reported and the check moves on.
FILESYSTEM_STORE_CHECK_TIMEOUT_S = 30.0

#: How many filesystem provider rows the startup check reads per page; it pages until the rows run out.
_STORE_CHECK_PAGE = 200


async def _check_folder(registry, row, now) -> dict:
    """What is wrong with the folder of a store that works; raises when this process cannot use it."""
    from primer.object_store.health import folder_problems

    store = await registry.get_provider(row.id)
    try:
        await store.initialize()        # a cached store says nothing about its folder now
    finally:
        await registry.release_provider(store)
    return await asyncio.to_thread(folder_problems, row.config.root, now)


async def _answer_in_time(running: dict, registry, row, now, timeout: float) -> dict:
    """The answer of :func:`_check_folder`. A check that does not answer stays in ``running`` and is waited for again: its
    thread is stuck on a dead mount, and a new one every hour would use up the threads of the whole process.
    """
    key = (row.id, row.config.root)
    task = running.pop(key, None)
    if task is None or task.done():
        task = asyncio.ensure_future(_check_folder(registry, row, now))
        # One that fails between two passes is asked again; asyncio would log its failure as never read.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
    running[key] = task
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        raise TimeoutError
    del running[key]
    return task.result()


async def check_filesystem_object_stores(
    registry,
    provider_storage,
    *,
    timeout: float = FILESYSTEM_STORE_CHECK_TIMEOUT_S,
    storage_provider=None,
    running: dict | None = None,
) -> list[str]:
    """Log every filesystem object store this process cannot use, and return their ids.

    Resolving each through ``registry.get_provider`` checks its root and marker, so a pod without the shared volume is
    named at boot. Never raises; a store that does not answer within ``timeout`` is reported and skipped. With
    ``storage_provider`` what it finds is also kept for the admins to read. ``running`` carries checks that never answered
    over to the next pass.
    """
    from primer.model.provider import ObjectStoreProviderType
    from primer.model.storage import FieldRef, OffsetPage, Op, OrderBy, Predicate, Value
    from primer.object_store.health import report_store

    now = datetime.now(UTC)
    running = {} if running is None else running
    filesystem_rows = Predicate(left=FieldRef(name="provider"), op=Op.EQ, right=Value(value=ObjectStoreProviderType.FILESYSTEM.value))
    unusable: list[str] = []
    offset = 0
    while True:
        try:
            # Ordered by id, so the offset pages neither skip nor repeat a row.
            page = await provider_storage.find(
                filesystem_rows, OffsetPage(offset=offset, length=_STORE_CHECK_PAGE, want_total=False), order_by=[OrderBy(field="id", direction="asc")],
            )
        except Exception:
            logger.exception("startup check of the filesystem object stores: the provider rows could not be read")
            return unusable
        for row in page.items:
            if row.provider is not ObjectStoreProviderType.FILESYSTEM:
                continue
            try:
                found, reason = await _answer_in_time(running, registry, row, now, timeout), None
            except TimeoutError:
                reason = f"the check did not answer within {timeout:g}s (is the volume mounted and reachable?)"
            except Exception as exc:  # noqa: BLE001 - the check reports every failure and never fails the boot
                reason = str(exc) or type(exc).__name__
            if reason is not None:
                found = {"unusable": (reason, now)}
                logger.error(
                    "object store %r (filesystem, root %r) is not usable in this process: %s", row.id, row.config.root, reason,
                )
                unusable.append(row.id)
            if storage_provider is not None:
                await report_store(storage_provider, store_id=row.id, host=socket.gethostname(), found=found)
        if len(page.items) < _STORE_CHECK_PAGE:
            return unusable
        offset += _STORE_CHECK_PAGE


async def watch_filesystem_object_stores(registry, provider_storage, storage_provider, *, every: float = 3600.0) -> None:
    """Check the folder stores now and every hour: a volume can go away while the process runs."""
    from primer.object_store.health import forget_old_problems

    running: dict = {}
    try:
        while True:
            try:
                await check_filesystem_object_stores(registry, provider_storage, storage_provider=storage_provider, running=running)
                await forget_old_problems(storage_provider, now=datetime.now(UTC))
            except Exception:  # noqa: BLE001 - the next pass tries again
                logger.exception("the check of the object stores failed")
            await asyncio.sleep(every)
    finally:
        for task in running.values():
            task.cancel()


async def recover_sessions(claim_engine, scheduler, storage_provider) -> None:
    """Re-arm the claim engine for persisted sessions that still need a worker after a restart.

    Only ``RUNNING`` or ``turn_status="claimable"`` rows: a clean turn rests a session WAITING, and arming all of those
    would call the LLM once per row. A parked row is armed only when ``parked_until`` is due or it is ``"resumable"``.
    """
    try:
        from datetime import datetime, timezone

        from primer.int.claim import ClaimKind as _ClaimKind
        from primer.model.storage import OffsetPage as _OffsetPage, Op as _Op
        from primer.model.workspace_session import (
            SessionStatus as _SessionStatus,
            WorkspaceSession as _WorkspaceSession,
        )
        from primer.storage.q import Q as _Q

        _now = datetime.now(timezone.utc)
        _session_storage = storage_provider.get_storage(_WorkspaceSession)
        # Filtered in the query so recovery does not load the whole session history.
        _running_q = _Q(_WorkspaceSession).where(
            "status", _SessionStatus.RUNNING.value,
        )
        _claimable_q = (
            _Q(_WorkspaceSession)
            .where("turn_status", "claimable")
            .where("status", _SessionStatus.ENDED.value, _Op.NE)
        )
        _live_predicate = _Q.or_(_running_q, _claimable_q).build()
        _recovered_running = 0
        _recovered_other = 0
        _offset = 0
        while True:
            _page = await _session_storage.find(
                _live_predicate,
                _OffsetPage(offset=_offset, length=200),
            )
            _items = list(_page.items)
            for _sess in _items:
                if _sess.status == _SessionStatus.ENDED:
                    continue
                if _sess.turn_status == "arming":
                    # A wake on another process is writing the turn's message and arms the claim itself; the messaging
                    # sweep heals a stale arm.
                    continue
                if _sess.parked_status == "parked":
                    # A parked row has nothing to resume until its deadline passes, so only a due parked_until needs the
                    # lease.
                    _parked_until = _sess.parked_until
                    if _parked_until is not None and _parked_until.tzinfo is None:
                        _parked_until = _parked_until.replace(tzinfo=timezone.utc)
                    if _parked_until is None or _parked_until > _now:
                        continue
                try:
                    await claim_engine.upsert(_ClaimKind.SESSION, _sess.id)
                    if _sess.status == _SessionStatus.RUNNING:
                        # Also notify the scheduler (Postgres enqueue is pg_notify only; in-memory is idempotent).
                        try:
                            await scheduler.enqueue(_sess.id)
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "session recovery: scheduler.enqueue "
                                "failed for %s (lease will still be "
                                "claimable)", _sess.id, exc_info=True,
                            )
                        _recovered_running += 1
                    else:
                        _recovered_other += 1
                except Exception:
                    logger.exception(
                        "session recovery: failed to upsert lease "
                        "for %s", _sess.id,
                    )
            if len(_items) < 200:
                break
            _offset += 200
        if _recovered_running or _recovered_other:
            logger.info(
                "lifespan: session recovery — re-armed %d RUNNING + "
                "%d non-RUNNING leases from persisted state",
                _recovered_running, _recovered_other,
            )
    except Exception:  # noqa: BLE001 -- never break startup
        logger.exception("lifespan: session recovery failed")


async def recover_trigger_leases(
    claim_engine, storage_provider,
) -> None:
    """Re-arm the TRIGGER leases an in-memory claim engine loses on restart, or cron triggers stop firing.

    Arms every enabled scheduled or delayed trigger with a next fire due or pending; idempotent.
    """
    try:
        from primer.int.claim import (
            CLAIM_PRIORITY_OPERATOR,
            ClaimKind as _ClaimKind,
        )
        from primer.model.storage import OffsetPage as _OffsetPage
        from primer.model.trigger import Trigger as _Trigger
        from primer.storage.q import Q as _Q
        from primer.trigger.sources import get_source as _get_source

        _trigger_storage = storage_provider.get_storage(_Trigger)
        # ``next_fire_at IS NOT NULL`` is the SQL gate; ``enabled`` and ``eligible_for_claim`` are applied in Python.
        _trigger_q = _Q(_Trigger).where_not_null("next_fire_at").build()
        _armed_triggers = 0
        _offset = 0
        while True:
            _page = await _trigger_storage.find(
                _trigger_q, _OffsetPage(offset=_offset, length=200),
            )
            _items = list(_page.items)
            for _trigger in _items:
                if not _trigger.enabled or _trigger.next_fire_at is None:
                    continue
                if not getattr(
                    _get_source(_trigger.config.kind), "eligible_for_claim", False,
                ):
                    continue
                try:
                    try:
                        await claim_engine.upsert(
                            _ClaimKind.TRIGGER, _trigger.id,
                            priority=CLAIM_PRIORITY_OPERATOR,
                            next_attempt_at=_trigger.next_fire_at,
                        )
                    except TypeError:
                        # Older engine signatures do not take next_attempt_at: fall back to the bare upsert.
                        await claim_engine.upsert(
                            _ClaimKind.TRIGGER, _trigger.id,
                            priority=CLAIM_PRIORITY_OPERATOR,
                        )
                    _armed_triggers += 1
                except Exception:
                    logger.exception(
                        "trigger lease recovery: upsert failed for %s",
                        _trigger.id,
                    )
            if len(_items) < 200:
                break
            _offset += 200

        if _armed_triggers:
            logger.info(
                "lifespan: trigger lease recovery - re-armed %d trigger "
                "lease(s) from persisted state",
                _armed_triggers,
            )
    except Exception:  # noqa: BLE001 -- never break startup
        logger.exception("lifespan: trigger lease recovery failed")


async def sweep_orphaned_tool_call_tasks(claim_engine, storage_provider) -> None:
    """Void orphaned ``ToolCallTask`` rows and delete their leases, BEFORE the pool starts.

    The in-memory engine forgets its leases on restart, so such a row would sit unclaimed. The liveness rule is the
    executor's own (``task_is_live_for_session``); a voided row is written FAILED with a fenced ``patch_if`` (the
    adapter's terminal branch needs a claim token). ``GATED`` rows are included.
    """
    try:
        from datetime import datetime, timezone as _timezone

        from pydantic_core import to_jsonable_python

        from primer.int.claim import ClaimKind as _ClaimKind
        from primer.model.storage import OffsetPage as _OffsetPage
        from primer.model.tool_call_task import (
            ToolCallTask as _ToolCallTask,
            ToolCallTaskState as _ToolCallTaskState,
        )
        from primer.model.workspace_session import (
            WorkspaceSession as _WorkspaceSession,
        )
        from primer.session.tool_wait_batches import (
            task_is_live_for_session as _liveness,
        )
        from primer.storage.q import Q as _Q

        _task_storage = storage_provider.get_storage(_ToolCallTask)
        _session_storage = storage_provider.get_storage(_WorkspaceSession)
        _non_terminal_q = _Q(_ToolCallTask).where_in("state", [
            _ToolCallTaskState.QUEUED.value,
            _ToolCallTaskState.RUNNING.value,
            _ToolCallTaskState.GATED.value,
        ])
        _swept = 0
        _kept = 0
        # Voiding drops a row out of the result set, so the offset advances only past rows KEPT: a flat page step skips
        # survivors, and restarting at 0 loops forever on a page of live rows.
        _offset = 0
        while True:
            _page = await _task_storage.find(
                _non_terminal_q.build(),
                _OffsetPage(offset=_offset, length=200),
            )
            _items = list(_page.items)
            if not _items:
                break
            for _task in _items:
                _session = await _session_storage.get(_task.session_id)
                _live, _reason = _liveness(_task, _session)
                if _live:
                    _kept += 1
                    _offset += 1
                    continue
                _patch = to_jsonable_python({
                    "state": _ToolCallTaskState.FAILED.value,
                    "finished_at": datetime.now(_timezone.utc),
                    "last_error": _reason[:300],
                    "gate": None,
                })
                _updated = await _task_storage.patch_if(
                    _task.id,
                    _patch,
                    where={"state": [_task.state.value]},
                )
                if _updated is None:
                    # The row moved under us and still matches: step past it, the next boot or claim re-checks it.
                    _offset += 1
                    continue
                await claim_engine.delete_lease(_ClaimKind.TOOL_CALL, _task.id)
                _swept += 1
            if len(_items) < 200:
                break
        if _swept or _kept:
            logger.info(
                "lifespan: tool-call task sweep - voided %d orphaned row(s), "
                "kept %d live row(s)",
                _swept, _kept,
            )
    except Exception:  # noqa: BLE001 -- never break startup
        logger.exception("lifespan: tool-call task sweep failed")


# Only pending rows OLDER than this are re-fired: it is all that separates a re-fire from a live sibling's in-flight
# dispatch (a re-fire is a duplicate session). Larger delays the recovery of a dropped delivery by as long. See "Webhook
# delivery recovery" in docs/dev/subsystems/triggers.md.
_WEBHOOK_DELIVERY_GRACE_SECS_DEFAULT = 300.0


def _read_webhook_grace_secs() -> float:
    """Parse the grace override; a bad value is logged, not raised, as this runs at import and would stop the boot."""
    _raw = os.environ.get("PRIMER_WEBHOOK_RECOVERY_GRACE_SECS")
    if _raw is None:
        return _WEBHOOK_DELIVERY_GRACE_SECS_DEFAULT
    try:
        return float(_raw)
    except (TypeError, ValueError):
        logger.warning(
            "PRIMER_WEBHOOK_RECOVERY_GRACE_SECS=%r is not a number; "
            "falling back to the %.0fs default",
            _raw, _WEBHOOK_DELIVERY_GRACE_SECS_DEFAULT,
        )
        return _WEBHOOK_DELIVERY_GRACE_SECS_DEFAULT


_WEBHOOK_DELIVERY_GRACE_SECS = _read_webhook_grace_secs()

# Page size for the recovery sweep's scan of pending rows. Bounded by the
# OffsetPage contract (length is 1..200).
_WEBHOOK_RECOVERY_PAGE_SIZE = 200

# Give up after this many dispatch attempts, counted as they START, so a delivery that crashes the process or never gets
# marked is not re-fired on every boot. 3 leaves room for two crash recoveries.
_WEBHOOK_DELIVERY_MAX_ATTEMPTS = 3


async def _dispatch_recovered_deliveries(
    _ids: list[str],
    _storage,
    _cutoff: float,
    storage_provider,
    event_bus,
    claim_engine,
    scheduler,
    workspace_registry,
) -> int:
    """Re-read each collected id and dispatch those still eligible; return the number dispatched.

    Ids, not rows: each row carries a body of up to 1 MB, so holding them all is a boot OOM after a mass crash. The
    re-read also sees a live sibling's finalize.
    """
    from datetime import datetime, timezone as _tz

    from primer.api.routers.webhooks import _dispatch_webhook

    _refired = 0
    for _id in _ids:
        try:
            _row = await _storage.get(_id)
        except Exception:
            logger.exception(
                "webhook recovery: could not re-read delivery %s; "
                "skipping it this sweep", _id,
            )
            continue
        # Gone or finalized since collection, or already fired (a held interactive row stays pending past the grace).
        if _row is None or _row.status != "pending" or _row.fire_id is not None:
            continue
        # Checked again because the re-check pass reuses this with a new cutoff.
        if _row.created_at.timestamp() > _cutoff:
            continue
        # Poison-pill cap: give up loudly on a row that keeps coming back.
        if _row.attempts >= _WEBHOOK_DELIVERY_MAX_ATTEMPTS:
            logger.error(
                "webhook recovery: delivery %s exhausted %d attempts; "
                "marking failed and giving up",
                _row.id, _row.attempts,
            )
            try:
                await _storage.update(_row.model_copy(update={
                    "status": "failed",
                    "completed_at": datetime.now(_tz.utc),
                }))
            except Exception:
                logger.exception(
                    "webhook recovery: could not mark exhausted delivery "
                    "%s failed", _row.id,
                )
            continue
        # Record the attempt BEFORE dispatching, or a crash or a failing finalize is never counted.
        try:
            _row = await _storage.update(
                _row.model_copy(update={"attempts": _row.attempts + 1})
            )
        except Exception:
            # An attempt that cannot be counted is not taken; the row stays pending for a later boot.
            logger.exception(
                "webhook recovery: could not record an attempt for %s; "
                "skipping it this sweep", _row.id,
            )
            continue
        try:
            await _dispatch_webhook(
                _row.trigger_id,
                _row.extra_context,
                storage_provider,
                event_bus,
                claim_engine,
                scheduler,
                workspace_registry,
                delivery_id=_row.id,
            )
            _refired += 1
        except Exception:
            logger.exception(
                "webhook recovery: re-dispatch failed for %s", _row.id,
            )
    return _refired


async def _recheck_grace_skipped_deliveries(
    _ids: list[str],
    _delay: float,
    _storage,
    storage_provider,
    event_bus,
    claim_engine,
    scheduler,
    workspace_registry,
) -> None:
    """Sleep until the youngest grace-skipped row clears the window, then dispatch once.

    The boot sweep is one-shot, so without this such a row waits for the next boot. The lifespan owns and cancels the
    task.
    """
    from datetime import datetime, timezone as _tz

    try:
        await asyncio.sleep(_delay)
        # Recompute against the clock we woke on, not the sweep's cutoff.
        _cutoff = (
            datetime.now(_tz.utc).timestamp() - _WEBHOOK_DELIVERY_GRACE_SECS
        )
        _refired = await _dispatch_recovered_deliveries(
            _ids,
            _storage,
            _cutoff,
            storage_provider,
            event_bus,
            claim_engine,
            scheduler,
            workspace_registry,
        )
        if _refired:
            logger.info(
                "lifespan: webhook recovery - re-dispatched %d delivery(ies) "
                "that were inside the grace window at boot", _refired,
            )
    except asyncio.CancelledError:
        # Shutdown. Anything still pending falls to the next boot's sweep.
        raise
    except Exception:  # noqa: BLE001 -- a background task must not die loudly
        logger.exception("lifespan: webhook grace re-check failed")


async def recover_webhook_deliveries(
    storage_provider,
    event_bus,
    claim_engine,
    scheduler,
    workspace_registry,
) -> asyncio.Task | None:
    """Re-dispatch the webhook deliveries a previous process left ``pending``.

    At-least-once: ``status`` is the dedupe (``fire_id`` does not help, as ``fired_at`` is recomputed). Rows inside the
    grace window are left to the returned task, which the caller must cancel on shutdown.
    """
    try:
        from datetime import datetime, timezone as _tz

        from primer.model.storage import OffsetPage as _OffsetPage
        from primer.model.webhook_delivery import WebhookDelivery
        from primer.storage.q import Q as _Q

        _storage = storage_provider.get_storage(WebhookDelivery)
        # status is filtered in SQL; the created_at grace is applied in
        # Python because a datetime is not a JSON-scalar predicate value.
        _pending_predicate = (
            _Q(WebhookDelivery).where("status", "pending").build()
        )
        _cutoff = datetime.now(_tz.utc).timestamp() - _WEBHOOK_DELIVERY_GRACE_SECS

        # Collect the stale set as ids BEFORE dispatching: dispatch changes the status this query pages over, so
        # dispatching while paging skips rows. Ids because the set is unbounded and each row carries its body.
        _stale_ids: list[str] = []
        # Ids skipped for the grace window, and when the youngest of them clears it.
        _grace_ids: list[str] = []
        _grace_deadline = 0.0
        _offset = 0
        while True:
            _page = await _storage.find(
                _pending_predicate,
                _OffsetPage(offset=_offset, length=_WEBHOOK_RECOVERY_PAGE_SIZE),
            )
            _items = list(_page.items)
            for _row in _items:
                _created = _row.created_at.timestamp()
                if _created <= _cutoff:
                    _stale_ids.append(_row.id)
                else:
                    # May be a live process's in-flight dispatch: leave it to the re-check.
                    _grace_ids.append(_row.id)
                    _grace_deadline = max(
                        _grace_deadline,
                        _created + _WEBHOOK_DELIVERY_GRACE_SECS,
                    )
            # Advance on the UNFILTERED page length: a page can be wholly grace-skipped while more remain.
            if len(_items) < _WEBHOOK_RECOVERY_PAGE_SIZE:
                break
            _offset += _WEBHOOK_RECOVERY_PAGE_SIZE

        _refired = await _dispatch_recovered_deliveries(
            _stale_ids,
            _storage,
            _cutoff,
            storage_provider,
            event_bus,
            claim_engine,
            scheduler,
            workspace_registry,
        )
        if _refired:
            logger.info(
                "lifespan: webhook recovery - re-dispatched %d stale "
                "pending delivery(ies) from persisted state", _refired,
            )

        if not _grace_ids:
            return None
        # Until the YOUNGEST skipped row clears the window, clamped to it in case of clock skew.
        _delay = min(
            max(_grace_deadline - datetime.now(_tz.utc).timestamp(), 0.0),
            _WEBHOOK_DELIVERY_GRACE_SECS,
        )
        logger.info(
            "lifespan: webhook recovery - %d pending delivery(ies) are inside "
            "the %.0fs grace window; re-checking them in %.0fs",
            len(_grace_ids), _WEBHOOK_DELIVERY_GRACE_SECS, _delay,
        )
        return asyncio.create_task(
            _recheck_grace_skipped_deliveries(
                _grace_ids,
                _delay,
                _storage,
                storage_provider,
                event_bus,
                claim_engine,
                scheduler,
                workspace_registry,
            ),
            name="webhook-recovery-grace-recheck",
        )
    except Exception:  # noqa: BLE001 -- never break startup
        logger.exception("lifespan: webhook recovery failed")
        return None


async def recover_interrupted_indexing(storage_provider, provider_registry, ssr, indexing_jobs) -> None:
    """Resume a search backfill a restart interrupted, as a background IndexingJobs task; a failure is only logged."""
    from primer.knowledge.lifecycle import resume_interrupted_indexing

    try:
        await resume_interrupted_indexing(storage_provider, provider_registry, ssr, indexing_jobs)
    except Exception:  # noqa: BLE001 -- never break startup
        logger.exception("lifespan: indexing recovery failed")


async def recover_ic_bootstrap(storage_provider) -> None:
    """Mark an internal-collections bootstrap the previous process left "running" as failed, so it can be re-run."""
    from primer.model.internal import (
        INTERNAL_COLLECTIONS_BOOTSTRAP_STATUS_ID,
        InternalCollectionsBootstrapStatus,
    )
    from datetime import datetime, timezone as _tz
    _status_storage = storage_provider.get_storage(
        InternalCollectionsBootstrapStatus
    )
    _stale = await _status_storage.get(
        INTERNAL_COLLECTIONS_BOOTSTRAP_STATUS_ID
    )
    if _stale is not None and _stale.status == "running":
        logger.warning(
            "ic bootstrap recovery: marking stale 'running' row as "
            "failed (attempt_id=%s)", _stale.attempt_id,
        )
        await _status_storage.update(_stale.model_copy(update={
            "status": "failed",
            "phase": None,
            "finished_at": datetime.now(_tz.utc),
            "error": (
                "bootstrap was interrupted by an API process "
                "restart; re-trigger when ready."
            ),
        }))


async def sample_claim_gauges_once(claim_engine) -> None:
    """Set ``claim_queue_depth`` and ``claim_active_count`` for every kind in one pass.

    Active means claimed and unexpired (an expired claim counts as neither). A kind with no row reads 0, or a drained
    queue would keep reporting its last depth.
    """
    import primer.observability.metrics as _m
    from primer.int.claim import ClaimKind
    _table = claim_engine._table  # noqa: SLF001
    _pool = claim_engine._storage.pool  # noqa: SLF001
    async with _pool.acquire() as _conn:
        _rows = await _conn.fetch(
            f"SELECT kind,"
            f" COUNT(*) FILTER (WHERE claimed_by IS NULL) AS queued,"
            f" COUNT(*) FILTER (WHERE claimed_by IS NOT NULL AND expires_at > now()) AS active"
            f" FROM {_table}"
            f" GROUP BY kind"
        )
    _by_kind = {_row["kind"]: _row for _row in _rows}
    for _kind in sorted(_by_kind.keys() | {_k.value for _k in ClaimKind}):
        _row = _by_kind.get(_kind)
        _m.claim_queue_depth.labels(_kind).set(_row["queued"] if _row else 0)
        _m.claim_active_count.labels(_kind).set(_row["active"] if _row else 0)


async def sample_claim_gauges(claim_engine) -> None:
    """Sample the claim gauges every 10 s; callers run it only for a Postgres-backed claim engine."""
    while True:
        try:
            await asyncio.sleep(10)
            await sample_claim_gauges_once(claim_engine)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.debug(
                "claim gauge sample failed", exc_info=True
            )
