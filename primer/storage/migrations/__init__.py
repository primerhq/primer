"""Ordered data migrations, through ``Storage[T]`` handles (never SQL, so both backends behave alike).

Each must be idempotent: a boot can stop between rewriting rows and stamping ``schema_version``, which is stamped after
each one; there are no downgrades. The chain starts at :data:`BASELINE`, where every 1.0 release ends: an older database
is refused (:class:`DatabaseTooOldError`) and primer 1.0.3 upgrades it.

To add one: ``mNNN_<slug>.py`` with a :class:`Migration` class numbered ``LATEST_VERSION + 1``,
appended to :data:`MIGRATIONS`. Rows are read with :mod:`primer.storage.migrations._rows`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from primer.int.storage_provider import StorageProvider
from primer.model.except_ import ConfigError
from primer.storage.migrations.m050_drop_session_reports import M050DropSessionReports
from primer.storage.migrations.m051_primer_child_sessions import M051PrimerChildSessions
from primer.storage.migrations.m052_retry_delay import M052RetryDelay
from primer.storage.migrations.m053_object_store_rename import M053ObjectStoreRename
from primer.storage.migrations.m054_primer_two_passes import M054PrimerTwoPasses
from primer.storage.migrations.m055_primer_rich_answers import M055PrimerRichAnswers
from primer.storage.migrations.m056_primer_live_blocks import M056PrimerLiveBlocks
from primer.storage.migrations.m057_remove_canvas import M057RemoveCanvas
from primer.storage.migrations.m058_delete_canvases import M058DeleteCanvases

logger = logging.getLogger(__name__)

#: The schema version every 1.0 release ends at. There are no steps below it.
BASELINE = 49


class DatabaseTooOldError(ConfigError):
    """The database never reached :data:`BASELINE`, so this build cannot upgrade it."""

    def __init__(self, version: int) -> None:
        super().__init__(
            f"This database is older than primer 1.0 (schema version {version or 'none'}). "
            "Start it once with primer 1.0.3, which upgrades it, then start this version. No data was changed."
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
MIGRATIONS: tuple[Migration, ...] = (
    M050DropSessionReports(), M051PrimerChildSessions(), M052RetryDelay(), M053ObjectStoreRename(),
    M054PrimerTwoPasses(), M055PrimerRichAnswers(), M056PrimerLiveBlocks(),
    M057RemoveCanvas(), M058DeleteCanvases(),
)

#: Highest version this build knows how to apply: the last migration's, or the baseline when there is none (never ``len``).
LATEST_VERSION: int = max((m.version for m in MIGRATIONS), default=BASELINE)


async def is_fresh_install(sp: StorageProvider) -> bool:
    """Whether the database is a new install, decided from what it holds: never migrated, never bootstrapped, and no
    user-reachable entity row. The bootstrap marker alone cannot say.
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
    """Whether the database is new; raises :class:`DatabaseTooOldError` for one older than :data:`BASELINE`. It changes
    no data, so a caller can refuse before writing anything.
    """
    fresh = await is_fresh_install(sp)
    if not fresh:
        _require_baseline((await sp.get_system_state()).schema_version or 0)
    return fresh


async def run_migrations(
    sp: StorageProvider, *, is_fresh_install: bool,
) -> int:
    """Apply the migrations newer than the stored ``schema_version`` and return the resulting version.

    A fresh install (decided by :func:`is_fresh_install`) baselines to :data:`LATEST_VERSION`; a database older than
    :data:`BASELINE` raises; a newer one is left untouched, with a warning. Runs under the provider's
    ``migration_lock``, with the version read inside it.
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
    """The storage preamble of every boot: refuse a database older than :data:`BASELINE` first, then ensure the content
    and event stores' schemas and migrate (or baseline). Returns the schema version.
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
