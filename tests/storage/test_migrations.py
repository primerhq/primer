"""Tests for the data-migration runner and its starting point.

The runner operates through ``Storage[T]`` handles rather than raw SQL, so
these tests exercise it against the SQLite backend and the behaviour holds
for Postgres by construction. The chain starts at the schema version of 1.0
and may be empty, so the runner tests drive synthetic migrations numbered
from 50, the first free number.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

import primer.storage.migrations as mig
from primer.int.storage_provider import StorageProvider
from primer.model.provider import SqliteConfig
from primer.model.user import User
from primer.storage.migrations import (
    BASELINE,
    LATEST_VERSION,
    MIGRATIONS,
    DatabaseTooOldError,
    is_fresh_install,
    prepare_storage,
    run_migrations,
)
from primer.storage.sqlite import SqliteStorageProvider

# asyncio_mode = "auto" in pyproject.toml, so async tests need no marker.

STAMPED_AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(
        SqliteConfig(path=str(tmp_path / "migrations.sqlite"))
    )
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


class _Fake:
    """A synthetic migration that records the version it applied, and can fail its first run."""

    def __init__(self, version: int, applied: list[int], *, fail_once: bool = False) -> None:
        self.version = version
        self.description = f"fake migration {version}"
        self._applied = applied
        self._fail_once = fail_once

    async def apply(self, _sp: StorageProvider) -> None:
        if self._fail_once:
            self._fail_once = False
            raise RuntimeError(f"crash in migration {self.version}")
        self._applied.append(self.version)


def _chain(monkeypatch: pytest.MonkeyPatch, *versions: int, fail_once_at: int | None = None) -> list[int]:
    """Install fake migrations ``versions`` as the chain; returns the list their runs are recorded in."""
    applied: list[int] = []
    chain = tuple(_Fake(v, applied, fail_once=v == fail_once_at) for v in versions)
    monkeypatch.setattr(mig, "MIGRATIONS", chain)
    monkeypatch.setattr(mig, "LATEST_VERSION", versions[-1])
    return applied


def _record_stamps(monkeypatch: pytest.MonkeyPatch, sp: StorageProvider) -> list[int]:
    stamps: list[int] = []
    real = sp.set_schema_version

    async def _stamp(version, *, migrated_at=None):
        stamps.append(version)
        await real(version, migrated_at=migrated_at)

    monkeypatch.setattr(sp, "set_schema_version", _stamp)
    return stamps


async def _add_user(sp: StorageProvider) -> None:
    await sp.get_storage(User).create(User(id="u1", username="ada", created_at=STAMPED_AT, role="admin"))


async def _database_dump(sp: SqliteStorageProvider) -> list[str]:
    """Every table and every row, as SQL text."""
    return [line async for line in sp.connection.iterdump()]


async def _stored_version(sp: SqliteStorageProvider, version: int) -> None:
    """Write ``version`` as it stands (``set_schema_version`` never lowers it)."""
    await sp.connection.execute("UPDATE system_state SET schema_version = ?", (version,))
    await sp.connection.commit()


# ---------------------------------------------------------------------------
# Registry invariants
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_the_baseline_is_the_schema_version_of_1_0(self) -> None:
        assert BASELINE == 49

    def test_versions_follow_the_baseline_without_gaps(self) -> None:
        versions = [m.version for m in MIGRATIONS]
        assert versions == list(range(BASELINE + 1, BASELINE + 1 + len(MIGRATIONS)))

    def test_latest_version_is_the_last_migration_or_the_baseline(self) -> None:
        assert LATEST_VERSION == (MIGRATIONS[-1].version if MIGRATIONS else BASELINE)

    def test_every_migration_has_a_description(self) -> None:
        assert all(m.description.strip() for m in MIGRATIONS)


# ---------------------------------------------------------------------------
# Fresh install or existing one
# ---------------------------------------------------------------------------


class TestIsFreshInstall:
    """Core review finding 5: "fresh" is decided from the data, never from the bootstrap marker alone (real SQLite)."""

    async def test_an_empty_database_is_fresh(self, sp: StorageProvider) -> None:
        assert await is_fresh_install(sp) is True

    async def test_a_migration_stamp_makes_it_an_existing_install(self, sp: StorageProvider) -> None:
        await sp.set_schema_version(20, migrated_at=STAMPED_AT)
        assert await is_fresh_install(sp) is False

    async def test_a_row_in_a_user_table_makes_it_an_existing_install(self, sp: StorageProvider) -> None:
        await _add_user(sp)
        assert await is_fresh_install(sp) is False

    async def test_a_webhook_delivery_alone_makes_it_an_existing_install(self, sp: StorageProvider) -> None:
        """A delivery is durable user data, so it forbids a fresh baseline."""
        from primer.model.webhook_delivery import WebhookDelivery

        await sp.get_storage(WebhookDelivery).create(
            WebhookDelivery(id="only-delivery", trigger_id="trigger-1", status="done", created_at=STAMPED_AT)
        )
        assert await is_fresh_install(sp) is False

    async def test_a_completed_bootstrap_makes_it_an_existing_install(self, sp: StorageProvider) -> None:
        await sp.set_bootstrap_completed(STAMPED_AT)
        assert await is_fresh_install(sp) is False


# ---------------------------------------------------------------------------
# The starting point
# ---------------------------------------------------------------------------


class TestStartingPoint:
    @pytest.mark.parametrize("version", [0, 1, 48], ids=["no-version", "0.x", "half-finished-upgrade"])
    async def test_a_database_older_than_1_0_is_refused_and_nothing_is_written(
        self, sp: SqliteStorageProvider, version: int
    ) -> None:
        await _add_user(sp)
        await _stored_version(sp, version)
        before = await _database_dump(sp)

        with pytest.raises(DatabaseTooOldError, match=rf"schema version {version or 'none'}\)") as refused:
            await prepare_storage(sp)

        assert "Start it once with primer 1.0.x" in str(refused.value)
        assert await _database_dump(sp) == before

    async def test_a_database_that_only_bootstrapped_is_refused(self, sp: SqliteStorageProvider) -> None:
        """A 0.x install with no user row is still not new: its bootstrap completed."""
        await sp.set_bootstrap_completed(STAMPED_AT)
        before = await _database_dump(sp)

        with pytest.raises(DatabaseTooOldError):
            await prepare_storage(sp)

        assert await _database_dump(sp) == before

    async def test_a_database_at_the_baseline_starts_with_nothing_written(self, sp: SqliteStorageProvider) -> None:
        await sp.set_schema_version(BASELINE, migrated_at=STAMPED_AT)
        await _add_user(sp)
        await prepare_storage(sp)  # a database 1.0 ran already has the content and event tables
        before = await _database_dump(sp)

        assert await prepare_storage(sp) == BASELINE

        # Every start rebuilds the text index, which rewrites its own bookkeeping row.
        index = 'INSERT INTO "document_content_fts_data"'
        after = await _database_dump(sp)
        assert [line for line in after if not line.startswith(index)] == [line for line in before if not line.startswith(index)]
        assert (await sp.get_system_state()).last_migration_at == STAMPED_AT

    async def test_a_fresh_database_is_stamped_at_the_baseline(self, sp: SqliteStorageProvider) -> None:
        assert await prepare_storage(sp) == BASELINE
        state = await sp.get_system_state()
        assert state.schema_version == BASELINE and state.last_migration_at is not None

    async def test_migration_50_on_a_baseline_database_is_applied_once_and_stamped(
        self, sp: SqliteStorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await sp.set_schema_version(BASELINE, migrated_at=STAMPED_AT)
        applied = _chain(monkeypatch, 50)

        assert await prepare_storage(sp) == 50
        assert await prepare_storage(sp) == 50

        assert applied == [50]
        assert (await sp.get_system_state()).schema_version == 50

    async def test_the_runner_refuses_an_old_database_before_applying(
        self, sp: SqliteStorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await sp.set_schema_version(48, migrated_at=STAMPED_AT)
        applied = _chain(monkeypatch, 50)

        with pytest.raises(DatabaseTooOldError):
            await run_migrations(sp, is_fresh_install=False)

        assert applied == []
        assert (await sp.get_system_state()).schema_version == 48


# ---------------------------------------------------------------------------
# Runner behaviour
# ---------------------------------------------------------------------------


class TestRunMigrations:
    async def test_fresh_install_baselines_without_applying(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fresh install has nothing to transform, so it baselines."""
        applied = _chain(monkeypatch, 50, 51)
        stamps = _record_stamps(monkeypatch, sp)

        assert await run_migrations(sp, is_fresh_install=True) == 51

        assert applied == [] and stamps == [51]
        assert (await sp.get_system_state()).last_migration_at is not None

    async def test_an_upgrade_applies_each_pending_migration_once_in_order_and_stamps_each(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await sp.set_schema_version(50)
        applied = _chain(monkeypatch, 50, 51, 52, 53)
        stamps = _record_stamps(monkeypatch, sp)

        assert await run_migrations(sp, is_fresh_install=False) == 53

        assert applied == stamps == [51, 52, 53]
        assert (await sp.get_system_state()).schema_version == 53

    async def test_double_apply_is_idempotent(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await sp.set_schema_version(BASELINE)
        applied = _chain(monkeypatch, 50, 51)

        assert await run_migrations(sp, is_fresh_install=False) == 51
        assert await run_migrations(sp, is_fresh_install=False) == 51

        assert applied == [50, 51]

    async def test_a_crash_after_migration_k_resumes_at_k_plus_one(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await sp.set_schema_version(BASELINE)
        applied = _chain(monkeypatch, 50, 51, 52, 53, fail_once_at=52)
        stamps = _record_stamps(monkeypatch, sp)

        with pytest.raises(RuntimeError, match="crash in migration 52"):
            await run_migrations(sp, is_fresh_install=False)
        assert applied == stamps == [50, 51]
        assert (await sp.get_system_state()).schema_version == 51
        applied.clear()
        stamps.clear()

        assert await run_migrations(sp, is_fresh_install=False) == 53
        assert applied == stamps == [52, 53]

    async def test_a_newer_database_is_left_alone_and_warned_about(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Older code against a newer DB must refuse rather than guess."""
        newer = LATEST_VERSION + 3
        await sp.set_schema_version(newer, migrated_at=STAMPED_AT)
        stamps = _record_stamps(monkeypatch, sp)

        with caplog.at_level(logging.WARNING):
            assert await run_migrations(sp, is_fresh_install=False) == newer

        state = await sp.get_system_state()
        assert stamps == []
        assert state.schema_version == newer and state.last_migration_at == STAMPED_AT
        assert any("newer than this build" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# set_schema_version storage contract
# ---------------------------------------------------------------------------


class TestSetSchemaVersion:
    async def test_stamps_version_and_timestamp(self, sp: StorageProvider) -> None:
        await sp.set_schema_version(7)
        state = await sp.get_system_state()
        assert state.schema_version == 7
        assert state.last_migration_at is not None

    async def test_overwrites_previous_value(self, sp: StorageProvider) -> None:
        await sp.set_schema_version(3)
        await sp.set_schema_version(4)
        state = await sp.get_system_state()
        assert state.schema_version == 4
