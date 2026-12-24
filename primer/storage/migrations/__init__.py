"""Ordered, idempotent, backend-agnostic data migrations.

Primer's entity storage is schemaless JSONB with per-model tables created
lazily on first handle use, so there is no DDL to version. What does need
versioning is the SHAPE of the data inside those tables: renaming a field,
splitting one entity into two, moving a value from one row to another.

Three properties make this safe without a heavyweight migration framework:

* **Backend-agnostic.** Migrations operate through ``Storage[T]`` handles,
  never raw SQL, so Postgres and SQLite behave identically with no
  duplicated statements. The cost is paged reads plus per-row updates,
  which is irrelevant at the scale of providers, agents, and collections.
* **Idempotent.** A boot can be interrupted between the rows being rewritten
  and the version being stamped, and the next boot runs the step again.
* **Forward-only.** ``schema_version`` is stamped after each migration
  commits, so a crash resumes from the last completed version. Downgrades
  are not attempted; see :func:`run_migrations`.

The chain starts at :data:`BASELINE`, the version every 1.0 release ends at,
and carries no steps below it. A database from before 1.0 is refused
(:class:`DatabaseTooOldError`); primer 1.0.x upgrades it.

To add a migration: create ``mNNN_<slug>.py`` exposing a class satisfying
:class:`Migration`, numbered ``LATEST_VERSION + 1`` (the first one is 50),
then append an instance to :data:`MIGRATIONS`. Rows are read with
:mod:`primer.storage.migrations._rows`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from primer.int.storage_provider import StorageProvider
from primer.model.except_ import ConfigError

logger = logging.getLogger(__name__)

#: The schema version every 1.0 release ends at. There are no steps below it.
BASELINE = 49


class DatabaseTooOldError(ConfigError):
    """The database never reached :data:`BASELINE`, so this build cannot upgrade it."""

    def __init__(self, version: int) -> None:
        super().__init__(
            f"This database is older than primer 1.0 (schema version {version or 'none'}). "
            "Start it once with primer 1.0.x, which upgrades it, then start this version. No data was changed."
        )


@runtime_checkable
class Migration(Protocol):
    """One versioned, idempotent transformation of stored data."""

    version: int
    description: str

    async def apply(self, sp: StorageProvider) -> None:
        """Transform stored rows. Must be safe to run more than once."""
        ...


#: Ordered registry, from ``BASELINE + 1`` on. Index position is not significant; ``version`` is.
MIGRATIONS: tuple[Migration, ...] = ()

#: Highest version this build knows how to apply: the last migration's, or the baseline when there is none (never ``len``).
LATEST_VERSION: int = max((m.version for m in MIGRATIONS), default=BASELINE)


async def is_fresh_install(sp: StorageProvider) -> bool:
    """Whether the database is a new install with nothing to migrate, decided from what it holds.

    The bootstrap marker alone cannot say: it stays empty on an install booted with ``auto_bootstrap: false`` and on one whose first bootstrap had errors,
    and treating those as fresh stamped the latest version over migrations they had never run (core review finding 5). An install is fresh only when
    no boot ever stamped a migration (``last_migration_at``), the bootstrap never completed, and none of the user-reachable entity tables holds a row.
    """
    from primer.model.api_token import ApiToken
    from primer.model.agent import Agent
    from primer.model.channel import Channel
    from primer.model.collection import Collection, Document
    from primer.model.graph import Graph
    from primer.model.providers.toolset import Toolset
    from primer.model.storage import CursorPage
    from primer.model.trigger import Trigger
    from primer.model.user import User
    from primer.model.webhook_delivery import WebhookDelivery
    from primer.model.workspace import Workspace, WorkspaceTemplate
    from primer.model.workspace_session import WorkspaceSession

    state = await sp.get_system_state()
    if state.bootstrap_completed_at is not None or state.last_migration_at is not None:
        return False
    for model in (
        User,
        Agent,
        Graph,
        Toolset,
        Collection,
        Document,
        Workspace,
        WorkspaceSession,
        WorkspaceTemplate,
        Channel,
        Trigger,
        WebhookDelivery,
        ApiToken,
    ):
        # find, not list: boot recovery pins that session reads go through find (index-friendly), and a cursor page needs no COUNT.
        page = await sp.get_storage(model).find(None, CursorPage(length=1))
        if page.items:
            return False
    return True


def _require_baseline(version: int) -> None:
    if version < BASELINE:
        raise DatabaseTooOldError(version)


async def check_database(sp: StorageProvider) -> bool:
    """Whether the database is a new install; raises :class:`DatabaseTooOldError` for one older than :data:`BASELINE`.

    Changes no data, so a caller can refuse before it writes anything.
    """
    fresh = await is_fresh_install(sp)
    if not fresh:
        _require_baseline((await sp.get_system_state()).schema_version or 0)
    return fresh


async def run_migrations(
    sp: StorageProvider, *, is_fresh_install: bool,
) -> int:
    """Apply every migration newer than the stored ``schema_version``.

    A fresh install has no rows to transform, so it baselines straight to
    :data:`LATEST_VERSION` rather than running the chain against an empty
    database. ``is_fresh_install`` is decided by the caller with
    :func:`is_fresh_install` (from the data, not the bootstrap marker alone).

    A database older than :data:`BASELINE` raises :class:`DatabaseTooOldError`
    and nothing is applied.

    When the database reports a version NEWER than this build understands,
    the runner logs a warning and returns without touching anything. Primer
    has no down-migration story, and guessing at one would be worse than
    refusing: the operator is running old code against a newer database and
    needs to know that, not have it silently half-handled.

    The chain runs under :meth:`StorageProvider.migration_lock`, and the
    version is read inside it: a process that waited while another applied
    the chain finds nothing left to do (GR-1).

    Returns the resulting schema version.
    """
    async with sp.migration_lock():
        return await _run_locked(sp, is_fresh_install=is_fresh_install)


async def _run_locked(sp: StorageProvider, *, is_fresh_install: bool) -> int:
    state = await sp.get_system_state()
    current = state.schema_version or 0

    if is_fresh_install:
        await sp.set_schema_version(LATEST_VERSION, migrated_at=datetime.now(UTC))
        logger.info(
            "fresh install; baselined schema version",
            extra={"schema_version": LATEST_VERSION},
        )
        return LATEST_VERSION

    _require_baseline(current)

    if current > LATEST_VERSION:
        logger.warning(
            "database schema version is newer than this build; "
            "refusing to downgrade",
            extra={"db_version": current, "build_version": LATEST_VERSION},
        )
        return current

    for migration in MIGRATIONS:
        if migration.version <= current:
            continue
        logger.info(
            "applying migration",
            extra={
                "version": migration.version,
                "description": migration.description,
            },
        )
        await migration.apply(sp)
        await sp.set_schema_version(
            migration.version, migrated_at=datetime.now(UTC),
        )
        current = migration.version

    return current


async def prepare_storage(sp: StorageProvider) -> int:
    """The storage preamble of every boot, ``primer api`` and ``primer init`` alike (GR-8).

    Refuses a database older than :data:`BASELINE` first, then ensures the
    content and event stores' schemas and applies the pending migrations, or
    baselines a fresh install to :data:`LATEST_VERSION`. Returns the resulting
    schema version.
    """
    fresh = await check_database(sp)
    await sp.get_content_store().ensure_schema()
    await sp.get_event_store().ensure_schema()
    return await run_migrations(sp, is_fresh_install=fresh)


__all__ = [
    "BASELINE",
    "LATEST_VERSION",
    "MIGRATIONS",
    "DatabaseTooOldError",
    "Migration",
    "check_database",
    "is_fresh_install",
    "prepare_storage",
    "run_migrations",
]
