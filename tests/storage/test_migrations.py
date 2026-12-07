"""Tests for the ordered data-migration runner.

The runner operates through ``Storage[T]`` handles rather than raw SQL, so
these tests exercise it against the SQLite backend and the behaviour holds
for Postgres by construction.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from primer.int.storage_provider import StorageProvider
from primer.model.provider import SqliteConfig
from primer.storage.migrations import (
    LATEST_VERSION,
    MIGRATIONS,
    run_migrations,
)
from primer.storage.migrations.m031_webhook_delivery_timestamps import (
    M031WebhookDeliveryTimestamps,
)
from primer.storage.sqlite import SqliteStorageProvider

# asyncio_mode = "auto" in pyproject.toml, so async tests need no marker.


@pytest_asyncio.fixture
async def sp(tmp_path: Path) -> AsyncIterator[StorageProvider]:
    provider = SqliteStorageProvider(
        SqliteConfig(path=str(tmp_path / "migrations.sqlite"))
    )
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


# ---------------------------------------------------------------------------
# Registry invariants
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_versions_are_contiguous_from_one(self) -> None:
        versions = [m.version for m in MIGRATIONS]
        assert versions == list(range(1, len(MIGRATIONS) + 1))

    def test_versions_are_unique(self) -> None:
        versions = [m.version for m in MIGRATIONS]
        assert len(set(versions)) == len(versions)

    def test_latest_version_matches_registry(self) -> None:
        assert LATEST_VERSION == len(MIGRATIONS)
        # Moved to 39 with m039 (the primer carry-forward): the local feat/compaction-anchors
        # branch carries an unmerged m039 of its own, and the registry keeps the versions
        # contiguous from one (a gap would re-run a migration on every boot and read a
        # fresh install's database as newer than the build), so the later-landing branch
        # renumbers and this pin moves with the renumber.
        assert LATEST_VERSION == 41

    def test_every_migration_has_a_description(self) -> None:
        assert all(m.description.strip() for m in MIGRATIONS)


async def test_m031_canonicalizes_existing_offset_and_naive_timestamps(
    sp: StorageProvider,
) -> None:
    from datetime import UTC, datetime

    from primer.model.webhook_delivery import WebhookDelivery

    assert isinstance(sp, SqliteStorageProvider)
    storage = sp.get_storage(WebhookDelivery)
    await storage.create(
        WebhookDelivery(
            id="legacy-delivery",
            trigger_id="trigger-1",
            status="done",
            created_at=datetime(2026, 11, 1, tzinfo=UTC),
            completed_at=datetime(2026, 10, 1, tzinfo=UTC),
        )
    )
    cursor = await sp.connection.execute(
        'SELECT data FROM "webhookdelivery" WHERE id = ?',
        ("legacy-delivery",),
    )
    raw = json.loads((await cursor.fetchone())[0])
    raw["created_at"] = "2026-11-01T05:30:00+05:30"
    raw["completed_at"] = "2026-10-01T00:00:00"
    raw["legacy_marker"] = "preserved"
    await sp.connection.execute(
        'UPDATE "webhookdelivery" SET data = ? WHERE id = ?',
        (json.dumps(raw), "legacy-delivery"),
    )
    await sp.connection.commit()

    migration = M031WebhookDeliveryTimestamps()
    await migration.apply(sp)
    await migration.apply(sp)

    cursor = await sp.connection.execute(
        'SELECT data FROM "webhookdelivery" WHERE id = ?',
        ("legacy-delivery",),
    )
    migrated = json.loads((await cursor.fetchone())[0])
    assert migrated["created_at"] == "2026-11-01T00:00:00.000000Z"
    assert migrated["completed_at"] == "2026-10-01T00:00:00.000000Z"
    assert migrated["legacy_marker"] == "preserved"


# ---------------------------------------------------------------------------
# Runner behaviour
# ---------------------------------------------------------------------------


class TestIsFreshInstall:
    """Core review finding 5: "fresh" is decided from the data, never from the bootstrap marker alone (real SQLite)."""

    async def test_an_empty_database_is_fresh(self, sp: StorageProvider) -> None:
        from primer.storage.migrations import is_fresh_install

        assert await is_fresh_install(sp) is True

    async def test_a_migration_stamp_makes_it_an_existing_install(self, sp: StorageProvider) -> None:
        from datetime import UTC, datetime

        from primer.storage.migrations import is_fresh_install

        await sp.set_schema_version(20, migrated_at=datetime.now(UTC))
        assert await is_fresh_install(sp) is False

    async def test_a_row_in_a_user_table_makes_it_an_existing_install(self, sp: StorageProvider) -> None:
        from datetime import UTC, datetime

        from primer.model.user import User
        from primer.storage.migrations import is_fresh_install

        await sp.get_storage(User).create(User(id="u1", username="ada", created_at=datetime.now(UTC), role="admin"))
        assert await is_fresh_install(sp) is False

    async def test_legacy_webhook_only_install_runs_m031(
        self,
        sp: StorageProvider,
    ) -> None:
        """A delivery is durable user data, so it forbids a fresh baseline."""
        from datetime import UTC, datetime

        from primer.model.webhook_delivery import WebhookDelivery
        from primer.storage.migrations import is_fresh_install

        assert isinstance(sp, SqliteStorageProvider)
        await sp.get_storage(WebhookDelivery).create(
            WebhookDelivery(
                id="legacy-only-delivery",
                trigger_id="trigger-legacy",
                status="done",
                created_at=datetime(2026, 11, 1, tzinfo=UTC),
                completed_at=datetime(2026, 10, 1, tzinfo=UTC),
            )
        )
        cursor = await sp.connection.execute(
            'SELECT data FROM "webhookdelivery" WHERE id = ?',
            ("legacy-only-delivery",),
        )
        raw = json.loads((await cursor.fetchone())[0])
        raw["created_at"] = "2026-11-01T04:00:00+04:00"
        raw["completed_at"] = "2026-10-01T00:00:00"
        await sp.connection.execute(
            'UPDATE "webhookdelivery" SET data = ? WHERE id = ?',
            (json.dumps(raw), "legacy-only-delivery"),
        )
        await sp.connection.commit()

        fresh = await is_fresh_install(sp)
        assert fresh is False
        assert await run_migrations(sp, is_fresh_install=fresh) == LATEST_VERSION

        cursor = await sp.connection.execute(
            'SELECT data FROM "webhookdelivery" WHERE id = ?',
            ("legacy-only-delivery",),
        )
        migrated = json.loads((await cursor.fetchone())[0])
        assert migrated["created_at"] == "2026-11-01T00:00:00.000000Z"
        assert migrated["completed_at"] == "2026-10-01T00:00:00.000000Z"

    async def test_a_completed_bootstrap_makes_it_an_existing_install(self, sp: StorageProvider) -> None:
        from datetime import UTC, datetime

        from primer.storage.migrations import is_fresh_install

        await sp.set_bootstrap_completed(datetime.now(UTC))
        assert await is_fresh_install(sp) is False


class TestRunMigrations:
    async def test_fresh_install_baselines_without_applying(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fresh install has nothing to transform, so it baselines."""
        applied: list[int] = []
        for migration in MIGRATIONS:
            monkeypatch.setattr(
                migration,
                "apply",
                _recording_apply(migration.version, applied),
                raising=False,
            )

        result = await run_migrations(sp, is_fresh_install=True)

        assert result == LATEST_VERSION
        assert applied == []
        state = await sp.get_system_state()
        assert state.schema_version == LATEST_VERSION
        assert state.last_migration_at is not None

    async def test_existing_install_converges_on_latest(
        self, sp: StorageProvider
    ) -> None:
        result = await run_migrations(sp, is_fresh_install=False)

        assert result == LATEST_VERSION
        state = await sp.get_system_state()
        assert state.schema_version == LATEST_VERSION

    async def test_pending_migration_runs_and_stamps(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A migration above the stored version runs and advances it.

        Driven with a synthetic registry rather than the real one so the
        test keeps meaning as migrations are added: with schema_version
        defaulting to 1, whether any SHIPPED migration is pending depends
        on how many exist.
        """
        applied: list[int] = []
        fake = _FakeMigration(version=2, sink=applied)
        monkeypatch.setattr(
            "primer.storage.migrations.MIGRATIONS", (fake,),
        )
        monkeypatch.setattr("primer.storage.migrations.LATEST_VERSION", 2)

        result = await run_migrations(sp, is_fresh_install=False)

        assert applied == [2]
        assert result == 2
        state = await sp.get_system_state()
        assert state.schema_version == 2
        assert state.last_migration_at is not None

    async def test_already_applied_migrations_are_skipped(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """schema_version = N means migrations 1..N have already run."""
        await sp.set_schema_version(LATEST_VERSION)
        applied: list[int] = []
        for migration in MIGRATIONS:
            monkeypatch.setattr(
                migration,
                "apply",
                _recording_apply(migration.version, applied),
                raising=False,
            )

        await run_migrations(sp, is_fresh_install=False)

        assert applied == []

    async def test_double_apply_is_idempotent(self, sp: StorageProvider) -> None:
        await run_migrations(sp, is_fresh_install=False)
        first = await sp.get_system_state()
        await run_migrations(sp, is_fresh_install=False)
        second = await sp.get_system_state()

        assert second.schema_version == first.schema_version == LATEST_VERSION

    async def test_future_version_warns_and_does_not_downgrade(
        self, sp: StorageProvider, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Older code against a newer DB must refuse rather than guess."""
        future = LATEST_VERSION + 5
        await sp.set_schema_version(future)

        with caplog.at_level(logging.WARNING):
            result = await run_migrations(sp, is_fresh_install=False)

        assert result == future
        state = await sp.get_system_state()
        assert state.schema_version == future
        assert any(
            "newer than this build" in record.getMessage()
            for record in caplog.records
        )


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


class TestSingleBootCharacterization:
    """What one boot does today, pinned before the concurrent-boot lock (GR-1) wraps the chain; these must not change."""

    @staticmethod
    def _spy(sp: StorageProvider, monkeypatch: pytest.MonkeyPatch, *, fail_once_at: int | None = None) -> tuple[list[int], list[int]]:
        applied: list[int] = []
        stamps: list[int] = []
        failed: list[int] = []
        for migration in MIGRATIONS:
            async def _apply(_sp, v=migration.version):
                if v == fail_once_at and not failed:
                    failed.append(v)
                    raise RuntimeError(f"crash in migration {v}")
                applied.append(v)
            monkeypatch.setattr(migration, "apply", _apply, raising=False)
        real_stamp = sp.set_schema_version

        async def _stamp(version, *, migrated_at=None):
            stamps.append(version)
            await real_stamp(version, migrated_at=migrated_at)

        monkeypatch.setattr(sp, "set_schema_version", _stamp)
        return applied, stamps

    async def test_a_fresh_install_baselines_straight_to_latest(self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch) -> None:
        applied, stamps = self._spy(sp, monkeypatch)
        assert await run_migrations(sp, is_fresh_install=True) == LATEST_VERSION
        assert applied == [] and stamps == [LATEST_VERSION]

    async def test_an_upgrade_applies_each_pending_migration_once_in_order_and_stamps_each(
        self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await sp.set_schema_version(20)
        applied, stamps = self._spy(sp, monkeypatch)
        assert await run_migrations(sp, is_fresh_install=False) == LATEST_VERSION
        assert applied == stamps == list(range(21, LATEST_VERSION + 1))
        assert (await sp.get_system_state()).schema_version == LATEST_VERSION

    async def test_a_newer_database_is_refused_and_nothing_is_written(self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch) -> None:
        from datetime import UTC, datetime

        stamped_at = datetime(2026, 1, 1, tzinfo=UTC)
        await sp.set_schema_version(LATEST_VERSION + 3, migrated_at=stamped_at)
        applied, stamps = self._spy(sp, monkeypatch)
        assert await run_migrations(sp, is_fresh_install=False) == LATEST_VERSION + 3
        state = await sp.get_system_state()
        assert applied == [] and stamps == []
        assert state.schema_version == LATEST_VERSION + 3 and state.last_migration_at == stamped_at

    async def test_a_crash_after_migration_k_resumes_at_k_plus_one(self, sp: StorageProvider, monkeypatch: pytest.MonkeyPatch) -> None:
        await sp.set_schema_version(20)
        applied, stamps = self._spy(sp, monkeypatch, fail_once_at=23)
        with pytest.raises(RuntimeError, match="crash in migration 23"):
            await run_migrations(sp, is_fresh_install=False)
        assert applied == stamps == [21, 22]
        assert (await sp.get_system_state()).schema_version == 22
        applied.clear()
        stamps.clear()
        assert await run_migrations(sp, is_fresh_install=False) == LATEST_VERSION
        assert applied == stamps == list(range(23, LATEST_VERSION + 1))


def _recording_apply(version: int, sink: list[int]):
    async def _apply(_sp: StorageProvider) -> None:
        sink.append(version)

    return _apply


class _FakeMigration:
    """Stand-in migration so runner tests do not depend on the real chain."""

    def __init__(self, *, version: int, sink: list[int]) -> None:
        self.version = version
        self.description = f"fake migration {version}"
        self._sink = sink

    async def apply(self, _sp: StorageProvider) -> None:
        self._sink.append(self.version)


# ---------------------------------------------------------------------------
# m003: the session cutover left channel and collection rows unreadable
# ---------------------------------------------------------------------------


async def test_m003_legacy_channel_loads_through_the_live_model(sp):
    """A channel written before bindings must survive the upgrade.

    The three agent-routing fields moved out of ``config.chats`` and
    ``ChatConfig`` forbids extras, so without the migration the live
    model rejects the row outright.
    """
    from primer.model.channel import Channel as LiveChannel
    from primer.storage.migrations.m003_session_cutover import Channel as ChannelView

    legacy = sp.get_storage(ChannelView)
    await legacy.create(
        ChannelView(
            id="channel-legacy",
            provider_id="slack-1",
            provider="slack",
            external_id="C0123",
            config={
                "chats": {
                    "enabled": True,
                    "relay_mode": "all",
                    "default_agent": None,
                    "allowed_agents": [],
                    "allow_agent_switch": False,
                }
            },
        )
    )

    with pytest.raises(Exception):
        await sp.get_storage(LiveChannel).get("channel-legacy")

    await run_migrations(sp, is_fresh_install=False)

    row = await sp.get_storage(LiveChannel).get("channel-legacy")
    assert row is not None
    # The setting that outlived the cutover is still there. relay_mode outlived it too, until m018 dropped it (it was never read).
    assert row.config.chats.enabled is True
    assert "relay_mode" not in row.config.chats.model_dump()


async def test_m003_legacy_collection_search_moves_under_search(sp):
    """embedder and search_provider_id move into the nested search block."""
    from primer.model.collection import Collection as LiveCollection
    from primer.storage.migrations.m003_session_cutover import (
        Collection as CollectionView,
    )

    legacy = sp.get_storage(CollectionView)
    await legacy.create(
        CollectionView(
            id="collection-legacy",
            description="a wiki written before the move",
            embedder={"provider_id": "emb-1", "model": "text-embedding-3-small"},
            search_provider_id="vec-1",
            search={
                "cer": {"provider_id": "cer-1", "model": "cross-encoder/ms-marco"},
                "mmr": {"lambda_mult": 0.5},
            },
        )
    )

    with pytest.raises(Exception):
        await sp.get_storage(LiveCollection).get("collection-legacy")

    await run_migrations(sp, is_fresh_install=False)

    row = await sp.get_storage(LiveCollection).get("collection-legacy")
    assert row is not None
    assert row.search is not None
    assert row.search.embedder.provider_id == "emb-1"
    assert row.search.embedder.model == "text-embedding-3-small"
    assert row.search.vector_store_provider_id == "vec-1"
    # The rerank config rides along under its new name; mmr has no home.
    assert row.search.cross_encoder is not None
    assert row.search.cross_encoder.provider_id == "cer-1"
    # The vectors the old build wrote are still in the store, so the row
    # must not claim an index pass is in flight.
    assert row.search.state == "ready"


async def test_m003_collection_without_a_vector_store_stays_grep_only(sp):
    """A row with no complete legacy config is not given an invented one."""
    from primer.model.collection import Collection as LiveCollection
    from primer.storage.migrations.m003_session_cutover import (
        Collection as CollectionView,
    )

    await sp.get_storage(CollectionView).create(
        CollectionView(
            id="collection-grep",
            description="never had a vector store",
            search={"mmr": {"lambda_mult": 0.5}},
        )
    )

    await run_migrations(sp, is_fresh_install=False)

    row = await sp.get_storage(LiveCollection).get("collection-grep")
    assert row is not None
    assert row.search is None


async def test_m003_is_idempotent(sp):
    """Re-running over already-migrated rows changes nothing."""
    from primer.model.collection import Collection as LiveCollection
    from primer.storage.migrations.m003_session_cutover import (
        Collection as CollectionView,
        M003SessionCutover,
    )

    await sp.get_storage(CollectionView).create(
        CollectionView(
            id="collection-twice",
            description="migrated twice",
            embedder={"provider_id": "emb-1", "model": "text-embedding-3-small"},
            search_provider_id="vec-1",
        )
    )

    await run_migrations(sp, is_fresh_install=False)
    first = await sp.get_storage(LiveCollection).get("collection-twice")

    await M003SessionCutover().apply(sp)
    second = await sp.get_storage(LiveCollection).get("collection-twice")

    assert first is not None and second is not None
    assert first.search.model_dump() == second.search.model_dump()


async def test_m003_legacy_document_gets_a_slug_and_parent(sp):
    """Documents identified by name gain slug and parent_id from path.

    Without this the tree endpoint 500s on every collection an upgraded
    install already had, because slug is required on the live model.
    """
    from primer.model.collection import Document as LiveDocument
    from primer.storage.migrations.m004_document_slugs import (
        Document as DocumentView,
    )

    legacy = sp.get_storage(DocumentView)
    await legacy.create(
        DocumentView(
            id="document-root",
            collection_id="coll-1",
            name="guides",
            path="guides",
        )
    )
    await legacy.create(
        DocumentView(
            id="document-child",
            collection_id="coll-1",
            name="onboarding.md",
            path="guides/onboarding.md",
        )
    )

    with pytest.raises(Exception):
        await sp.get_storage(LiveDocument).get("document-child")

    await run_migrations(sp, is_fresh_install=False)

    docs = sp.get_storage(LiveDocument)
    root = await docs.get("document-root")
    child = await docs.get("document-child")
    assert root is not None and child is not None
    assert root.slug == "guides"
    assert root.parent_id is None
    assert child.slug == "onboarding.md"
    # The child is wired to the row that owns its parent path, not to the
    # path string, so the tree can walk it.
    assert child.parent_id == "document-root"
    # path is untouched: it was already correct and the tree reads it.
    assert child.path == "guides/onboarding.md"


async def test_m005_synthesises_the_directory_a_flat_document_names(sp):
    """Pre-tree data is flat: a nested path with no row at its parent.

    Demoting the child to a root would keep it readable but leave its path
    inconsistent with its slug, so the first move would compute a new path
    and strand the body under the old one. The directory is created instead.
    """
    from primer.knowledge.tree import DocumentTreeService
    from primer.model.collection import Document as LiveDocument
    from primer.storage.migrations.m005_document_directories import (
        Document as DocumentView,
    )

    await sp.get_content_store().ensure_schema()
    await sp.get_storage(DocumentView).create(
        DocumentView(
            id="document-flat",
            collection_id="coll-1",
            name="deploy-bot.md",
            path="cookbook/deploy-bot.md",
        )
    )
    await sp.get_content_store().upsert(
        document_id="document-flat", collection_id="coll-1",
        path="cookbook/deploy-bot.md", content="how to deploy",
    )

    await run_migrations(sp, is_fresh_install=False)

    docs = sp.get_storage(LiveDocument)
    child = await docs.get("document-flat")
    assert child is not None
    assert child.slug == "deploy-bot.md"
    assert child.parent_id is not None, "the directory should have been created"

    parent = await docs.get(child.parent_id)
    assert parent is not None
    assert parent.slug == "cookbook"
    assert parent.path == "cookbook"
    assert parent.parent_id is None

    # The synthesised directory resolves as a parent, which is what the
    # tree service needs to list or create anything beneath it.
    tree = DocumentTreeService(sp)
    page = await tree.read(collection_id="coll-1", path="cookbook/deploy-bot.md")
    assert page.body == "how to deploy"
    # path is still parent.path + "/" + slug, so a move cannot strand the body.
    assert child.path == f"{parent.path}/{child.slug}"

    # Re-running must not build a second directory alongside the first.
    from primer.model.storage import OffsetPage
    from primer.storage.migrations.m005_document_directories import (
        M005DocumentDirectories,
    )

    before = (await docs.list(OffsetPage(offset=0, length=100))).items
    await M005DocumentDirectories().apply(sp)
    after = (await docs.list(OffsetPage(offset=0, length=100))).items
    assert len(after) == len(before)
    assert {d.id for d in after} == {d.id for d in before}


async def test_m005_adopts_a_directory_another_pod_created_first(sp):
    """Every pod runs the chain on boot, so two can build the same directory.

    The content store's path uniqueness makes the loser lose. It must adopt
    the winner's node and clean up the row it had already written, rather
    than leaving a document behind that nothing can resolve.
    """
    from primer.model.collection import Document as LiveDocument
    from primer.model.except_ import ConflictError
    from primer.model.storage import OffsetPage
    from primer.storage.migrations.m005_document_directories import (
        Document as DocumentView,
        M005DocumentDirectories,
    )

    content = sp.get_content_store()
    await content.ensure_schema()
    docs = sp.get_storage(DocumentView)
    await docs.create(
        DocumentView(
            id="document-child",
            collection_id="coll-1",
            path="cookbook/x.md",
            slug="x.md",
        )
    )
    await content.upsert(
        document_id="document-child", collection_id="coll-1",
        path="cookbook/x.md", content="body",
    )

    # The other pod wins the directory: the path is taken by its node.
    winner_id = LiveDocument(collection_id="_", slug="x", path="x").id
    real_upsert = type(content).upsert
    seeded: dict[str, bool] = {}

    async def upsert_that_loses(self, *, document_id, collection_id, path, content, conn=None):
        if path == "cookbook" and not seeded.get("done"):
            seeded["done"] = True
            await real_upsert(
                self, document_id=winner_id, collection_id=collection_id,
                path=path, content="", conn=conn,
            )
            raise ConflictError(f"path {path!r} is taken")
        return await real_upsert(
            self, document_id=document_id, collection_id=collection_id,
            path=path, content=content, conn=conn,
        )

    import pytest as _pytest
    mp = _pytest.MonkeyPatch()
    mp.setattr(type(content), "upsert", upsert_that_loses)
    try:
        await M005DocumentDirectories().apply(sp)
    finally:
        mp.undo()

    assert seeded.get("done"), "the losing upsert never fired"

    live = sp.get_storage(LiveDocument)
    child = await live.get("document-child")
    assert child is not None
    # It adopted the winner rather than pointing at the row it wrote.
    assert child.parent_id == winner_id

    # And it left nothing behind. Every surviving row's path must resolve
    # to that row: an orphan's path resolves to the winner instead, which a
    # mere not-None check would happily accept.
    rows = (await docs.list(OffsetPage(offset=0, length=100))).items
    for row in rows:
        if row.path:
            owner = await content.resolve_id(row.collection_id, row.path)
            assert owner == row.id, (
                f"document {row.id} sits at {row.path}, which resolves to {owner}"
            )


# ---------------------------------------------------------------------------
# m006: agent grants rewritten for the unified search tool
# ---------------------------------------------------------------------------


async def test_m006_rewrites_and_dedupes_search_grants(sp):
    """Both retired ids collapse to one collections__search, order kept."""
    from primer.model.agent import Agent as LiveAgent
    from primer.storage.migrations.m006_unified_search_grants import (
        Agent as AgentView,
    )

    # The extras (description, model) ride through the view untouched and
    # are what make the row readable by the live model afterwards.
    await sp.get_storage(AgentView).create(AgentView(
        id="agent-old",
        description="pre-cutover agent",
        model={"profile_id": "prov--m"},
        tools=["collections__grep_collection", "web__web_fetch",
               "collections__semantic_search"],
    ))

    await run_migrations(sp, is_fresh_install=False)

    row = await sp.get_storage(LiveAgent).get("agent-old")
    assert row is not None
    assert row.tools == ["collections__search", "web__web_fetch"]


async def test_m006_leaves_untouched_grants_alone(sp):
    """Idempotent, and a clean grant is not rewritten."""
    from primer.storage.migrations.m006_unified_search_grants import (
        Agent as AgentView,
        M006UnifiedSearchGrants,
    )

    await sp.get_storage(AgentView).create(AgentView(
        id="agent-clean", tools=["collections__search"],
    ))

    await run_migrations(sp, is_fresh_install=False)
    await M006UnifiedSearchGrants().apply(sp)  # re-run converges

    row = await sp.get_storage(AgentView).get("agent-clean")
    assert row.tools == ["collections__search"]


# ---------------------------------------------------------------------------
# m012: workspaces own a create-time template snapshot
# ---------------------------------------------------------------------------


async def test_m012_snapshots_the_full_template_on_a_legacy_workspace(sp):
    from primer.model.workspace import Workspace as LiveWorkspace
    from primer.storage.migrations.m012_workspace_template_snapshots import (
        M012WorkspaceTemplateSnapshots,
        Workspace as WorkspaceView,
        WorkspaceTemplate as TemplateView,
    )

    await sp.get_storage(TemplateView).create(
        TemplateView(
            id="tpl-legacy",
            provider_id="local",
            description="the create-time recipe",
            backend={"kind": "local"},
            env={"TOKEN": "secret-value"},
            files=[],
            resources={"network": "egress"},
        )
    )
    await sp.get_storage(WorkspaceView).create(
        WorkspaceView(
            id="ws-legacy",
            template_id="tpl-legacy",
            provider_id="local",
            created_at="2026-10-21T00:00:00Z",
            phase="running",
            runtime_meta={"url": "ws://runtime.test:5959/", "token": "runtime-token"},
        )
    )

    await M012WorkspaceTemplateSnapshots().apply(sp)

    row = await sp.get_storage(LiveWorkspace).get("ws-legacy")
    assert row is not None and row.template_snapshot is not None
    assert row.template_snapshot.id == "tpl-legacy"
    assert row.template_snapshot.description == "the create-time recipe"
    assert row.template_snapshot.env["TOKEN"].get_secret_value() == "secret-value"


async def test_m012_keeps_an_existing_snapshot(sp):
    from primer.model.workspace import Workspace as LiveWorkspace
    from primer.storage.migrations.m012_workspace_template_snapshots import (
        M012WorkspaceTemplateSnapshots,
        Workspace as WorkspaceView,
        WorkspaceTemplate as TemplateView,
    )

    old = {
        "id": "tpl-old", "provider_id": "local", "description": "original",
        "backend": {"kind": "local"},
    }
    await sp.get_storage(TemplateView).create(
        TemplateView(**{**old, "description": "edited later"})
    )
    await sp.get_storage(WorkspaceView).create(
        WorkspaceView(
            id="ws-snapshotted",
            template_id="tpl-old",
            template_snapshot=old,
            provider_id="local",
            created_at="2026-10-21T00:00:00Z",
            phase="running",
            runtime_meta={"url": "ws://runtime.test:5959/", "token": "runtime-token"},
        )
    )

    await M012WorkspaceTemplateSnapshots().apply(sp)

    row = await sp.get_storage(LiveWorkspace).get("ws-snapshotted")
    assert row is not None and row.template_snapshot is not None
    assert row.template_snapshot.description == "original"


# ---------------------------------------------------------------------------
# m013: stored hnsw_ef_search=40 upgraded to 100 on semantic-search providers
# ---------------------------------------------------------------------------


async def test_m013_raises_stored_hnsw_ef_search_40_to_100(sp):
    from primer.model.provider import SemanticSearchProvider as LiveSSP
    from primer.storage.migrations.m013_hnsw_ef_search_default import (
        M013HnswEfSearchDefault,
        SemanticSearchProvider as SSPView,
    )

    storage = sp.get_storage(SSPView)
    await storage.create(
        SSPView(
            id="lance",
            provider="lance",
            config={
                "path": "/var/data/lance",
                "hnsw_m": 16,
                "hnsw_ef_construction": 64,
                "hnsw_ef_search": 40,
                "index_min_rows": 1000,
            },
        )
    )
    await storage.create(
        SSPView(
            id="pg-legacy",
            provider="pgvector",
            config={
                "hostname": "pg.internal",
                "port": 5432,
                "username": "primer",
                "password": "secret-password",
                "database": "primer_db",
                "hnsw_ef_search": 40,
            },
        )
    )
    await storage.create(
        SSPView(
            id="lance-custom",
            provider="lance",
            config={
                "path": "/var/data/lance-custom",
                "hnsw_m": 16,
                "hnsw_ef_construction": 64,
                "hnsw_ef_search": 80,
                "index_min_rows": 1000,
            },
        )
    )

    await M013HnswEfSearchDefault().apply(sp)

    live = sp.get_storage(LiveSSP)
    lance = await live.get("lance")
    assert lance is not None and lance.config.hnsw_ef_search == 100
    pg = await live.get("pg-legacy")
    assert pg is not None and pg.config.hnsw_ef_search == 100
    assert pg.config.password.get_secret_value() == "secret-password"
    custom = await live.get("lance-custom")
    assert custom is not None and custom.config.hnsw_ef_search == 80

