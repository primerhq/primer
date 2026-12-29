"""Tests for BootstrapRunner — idempotent first-boot provider creation.

Uses the real SQLite storage backend so we exercise actual persistence.
Each test gets an isolated tmp_path DB; no shared state between tests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from primer.bootstrap.defaults import (
    RESERVED_HUGGINGFACE_CROSS_ENCODER,
    RESERVED_HUGGINGFACE_EMBEDDER,
    RESERVED_LANCE_SSP,
    RESERVED_PGVECTOR_SSP,
    RESERVED_LOCAL_WORKSPACE_PROVIDER,
    RESERVED_LOCAL_WORKSPACE_TEMPLATE,
)
from primer.bootstrap.runner import BootstrapResult, BootstrapRunner
from primer.int.storage import Storage
from primer.model.common import Identifiable
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.provider import SqliteConfig
from primer.model.providers.object_store import LOCAL_OBJECT_STORE_ID
from primer.model.system_state import SystemState
from primer.storage.sqlite import SqliteStorageProvider


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def storage_provider(
    tmp_path: Path,
) -> AsyncIterator[SqliteStorageProvider]:
    """Fresh SQLite-backed storage provider per test."""
    cfg = SqliteConfig(path=tmp_path / "primer.sqlite")
    provider = SqliteStorageProvider(cfg)
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


@pytest.fixture
def root_dir(tmp_path: Path) -> Path:
    """Isolated root directory for provider file paths."""
    d = tmp_path / "primer_root"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _make_runner(
    storage: SqliteStorageProvider,
    root: Path,
    *,
    embedder_storage: Storage | None = None,
) -> BootstrapRunner:
    """Build a BootstrapRunner, optionally overriding the embedder storage."""
    return BootstrapRunner(
        storage=storage,
        embedder_storage=embedder_storage or storage.get_storage(
            __import__(
                "primer.model.provider", fromlist=["EmbeddingProvider"]
            ).EmbeddingProvider
        ),
        ssp_storage=storage.get_storage(
            __import__(
                "primer.model.provider", fromlist=["SemanticSearchProvider"]
            ).SemanticSearchProvider
        ),
        cross_encoder_storage=storage.get_storage(
            __import__(
                "primer.model.provider", fromlist=["CrossEncoderProvider"]
            ).CrossEncoderProvider
        ),
        workspace_provider_storage=storage.get_storage(
            __import__(
                "primer.model.workspace", fromlist=["WorkspaceProvider"]
            ).WorkspaceProvider
        ),
        workspace_template_storage=storage.get_storage(
            __import__(
                "primer.model.workspace", fromlist=["WorkspaceTemplate"]
            ).WorkspaceTemplate
        ),
        root_dir=root,
    )


# ---------------------------------------------------------------------------
# Broken storage helper
# ---------------------------------------------------------------------------


class _BrokenEmbedderStorage:
    """Storage stub whose create() always raises RuntimeError."""

    async def get(self, id: str) -> None:  # noqa: A002
        return None  # acts like absent so we reach create()

    async def create(self, entity: Any) -> Any:
        raise RuntimeError("simulated embedder storage failure")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_needs_bootstrap_true_on_fresh_db(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """needs_bootstrap() must be True on a newly-initialised DB."""
    runner = _make_runner(storage_provider, root_dir)
    assert await runner.needs_bootstrap() is True


@pytest.mark.asyncio
async def test_run_creates_all_four_providers(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """First run must create all reserved entities and stamp the marker."""
    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert set(result.created) == {
        RESERVED_LOCAL_WORKSPACE_PROVIDER,
        RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        LOCAL_OBJECT_STORE_ID,
        RESERVED_HUGGINGFACE_EMBEDDER,
        RESERVED_LANCE_SSP,
        RESERVED_HUGGINGFACE_CROSS_ENCODER,
    }
    assert result.skipped == [RESERVED_PGVECTOR_SSP]  # SQLite-mode: no Postgres to seed
    assert result.errors == []

    state = await storage_provider.get_system_state()
    assert state.bootstrap_completed_at is not None


@pytest.mark.asyncio
async def test_run_idempotent_skips_existing(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """Second run after a successful first run must skip all reserved entities."""
    runner = _make_runner(storage_provider, root_dir)

    first = await runner.run()
    assert first.errors == []

    second = await runner.run()
    assert second.created == []
    # Marker-set no-op path reports only the rows that exist; in this
    # SQLite-mode runner no pgvector row was created (no Postgres to seed
    # from), so it is absent here (unlike the force=True runs below, which
    # re-run the ensure steps and report it as skipped).
    assert set(second.skipped) == {
        RESERVED_LOCAL_WORKSPACE_PROVIDER,
        RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        RESERVED_HUGGINGFACE_EMBEDDER,
        RESERVED_LANCE_SSP,
        RESERVED_HUGGINGFACE_CROSS_ENCODER,
    }
    assert second.errors == []


@pytest.mark.asyncio
async def test_needs_bootstrap_false_after_success(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """needs_bootstrap() must be False once the marker is stamped."""
    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()
    assert result.errors == []
    assert await runner.needs_bootstrap() is False


@pytest.mark.asyncio
async def test_partial_failure_leaves_marker_null(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """If any _ensure_* step raises, bootstrap_completed_at stays null."""
    broken = _BrokenEmbedderStorage()
    runner = _make_runner(storage_provider, root_dir, embedder_storage=broken)

    result = await runner.run()

    # The huggingface embedder ensure must have errored.
    assert any(
        rid == RESERVED_HUGGINGFACE_EMBEDDER
        for rid, _ in result.errors
    ), f"Expected huggingface error; got {result.errors}"

    # Marker must NOT have been stamped.
    state = await storage_provider.get_system_state()
    assert state.bootstrap_completed_at is None


@pytest.mark.asyncio
async def test_partial_failure_other_ensures_still_run(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """A failure in one _ensure_* must not prevent the others from running."""
    broken = _BrokenEmbedderStorage()
    runner = _make_runner(storage_provider, root_dir, embedder_storage=broken)

    result = await runner.run()

    # All three non-broken providers should have been created.
    assert RESERVED_HUGGINGFACE_EMBEDDER not in result.created
    for rid in (
        RESERVED_LOCAL_WORKSPACE_PROVIDER,
        RESERVED_LANCE_SSP,
        RESERVED_HUGGINGFACE_CROSS_ENCODER,
    ):
        assert rid in result.created or rid in result.skipped, (
            f"{rid} not in created or skipped"
        )


@pytest.mark.asyncio
async def test_run_with_force_reruns_after_completion(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """run(force=True) ignores the marker and re-runs even if already done."""
    runner = _make_runner(storage_provider, root_dir)

    first = await runner.run()
    assert first.errors == []
    assert await runner.needs_bootstrap() is False

    # Second run with force — marker is set but force=True re-runs.
    # All already exist, so they should all be skipped (not re-created).
    second = await runner.run(force=True)
    assert second.created == []
    assert set(second.skipped) == {
        RESERVED_LOCAL_WORKSPACE_PROVIDER,
        RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        RESERVED_HUGGINGFACE_EMBEDDER,
        RESERVED_LANCE_SSP,
        RESERVED_PGVECTOR_SSP,
        RESERVED_HUGGINGFACE_CROSS_ENCODER,
    }
    assert second.errors == []


@pytest.mark.asyncio
async def test_run_no_op_when_marker_set_and_no_force(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """run() without force is a no-op when the marker is already set."""
    runner = _make_runner(storage_provider, root_dir)

    await runner.run()  # First run stamps the marker.
    result = await runner.run()  # Second run — marker set, no force.

    # Should skip everything (no new creates, no errors).
    assert result.created == []
    assert result.errors == []


@pytest.mark.asyncio
async def test_bootstrap_result_dataclass() -> None:
    """BootstrapResult is a plain dataclass with the expected fields."""
    r = BootstrapResult(created=["a"], skipped=["b"], errors=[("c", "reason")])
    assert r.created == ["a"]
    assert r.skipped == ["b"]
    assert r.errors == [("c", "reason")]


@pytest.mark.asyncio
async def test_bootstrap_creates_default_local_workspace_template(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """After run(), the workspace_template storage holds the reserved row."""
    from primer.model.workspace import WorkspaceTemplate

    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert RESERVED_LOCAL_WORKSPACE_TEMPLATE in result.created
    assert result.errors == []

    tpl_storage = storage_provider.get_storage(WorkspaceTemplate)
    tpl = await tpl_storage.get(RESERVED_LOCAL_WORKSPACE_TEMPLATE)
    assert tpl is not None
    assert tpl.provider_id == RESERVED_LOCAL_WORKSPACE_PROVIDER
    assert tpl.backend.kind == "local"


@pytest.mark.asyncio
async def test_bootstrap_skips_existing_local_workspace_template(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """If the reserved template already exists, runner adds it to skipped
    rather than created, and the existing row is preserved untouched.
    """
    from primer.model.workspace import (
        LocalTemplateConfig,
        WorkspaceTemplate,
    )

    tpl_storage = storage_provider.get_storage(WorkspaceTemplate)
    pre_existing = WorkspaceTemplate(
        id=RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        description="operator-pre-seeded description",
        provider_id=RESERVED_LOCAL_WORKSPACE_PROVIDER,
        backend=LocalTemplateConfig(),
    )
    await tpl_storage.create(pre_existing)

    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert RESERVED_LOCAL_WORKSPACE_TEMPLATE in result.skipped
    assert RESERVED_LOCAL_WORKSPACE_TEMPLATE not in result.created

    # Existing row preserved verbatim.
    got = await tpl_storage.get(RESERVED_LOCAL_WORKSPACE_TEMPLATE)
    assert got is not None
    assert got.description == "operator-pre-seeded description"


@pytest.mark.asyncio
async def test_run_skips_huggingface_defaults_when_dep_missing(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slim image: without the 'huggingface' extra (sentence-transformers)
    the default embedder + cross-encoder are SKIPPED (not created, not
    errored) so no unusable default provider is registered; bootstrap still
    completes and dep-independent defaults (e.g. the Lance SSP) are created."""
    import primer.common.optional as optional_mod

    from primer.model.provider import CrossEncoderProvider, EmbeddingProvider

    # Patch the helper's seam, not importlib.util: the helper binds
    # find_spec at import time, so patching the stdlib afterwards would
    # not be seen. One seam is the point of centralising these checks.
    real_find_spec = optional_mod._find_spec

    def fake_find_spec(name: str, *args: Any, **kwargs: Any):
        if name == "sentence_transformers":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(optional_mod, "_find_spec", fake_find_spec)

    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert RESERVED_HUGGINGFACE_EMBEDDER not in result.created
    assert RESERVED_HUGGINGFACE_CROSS_ENCODER not in result.created
    assert RESERVED_HUGGINGFACE_EMBEDDER in result.skipped
    assert RESERVED_HUGGINGFACE_CROSS_ENCODER in result.skipped
    assert result.errors == []
    # The provider rows were NOT persisted.
    assert await storage_provider.get_storage(EmbeddingProvider).get(
        RESERVED_HUGGINGFACE_EMBEDDER) is None
    assert await storage_provider.get_storage(CrossEncoderProvider).get(
        RESERVED_HUGGINGFACE_CROSS_ENCODER) is None
    # Skips are not errors, so bootstrap completes + the marker is stamped.
    state = await storage_provider.get_system_state()
    assert state.bootstrap_completed_at is not None
    # lancedb is present here, so the Lance SSP is still created.
    assert RESERVED_LANCE_SSP in result.created


@pytest.mark.asyncio
async def test_run_skips_lance_ssp_when_lancedb_missing(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the 'lance' extra (lancedb) the default Lance SSP is skipped."""
    import primer.common.optional as optional_mod

    from primer.model.provider import SemanticSearchProvider

    # See the note in the huggingface skip test: patch the helper's seam.
    real_find_spec = optional_mod._find_spec

    def fake_find_spec(name: str, *args: Any, **kwargs: Any):
        if name == "lancedb":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(optional_mod, "_find_spec", fake_find_spec)

    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert RESERVED_LANCE_SSP not in result.created
    assert RESERVED_LANCE_SSP in result.skipped
    assert result.errors == []
    assert await storage_provider.get_storage(SemanticSearchProvider).get(
        RESERVED_LANCE_SSP) is None
    # sentence-transformers present → huggingface defaults still created.
    assert RESERVED_HUGGINGFACE_EMBEDDER in result.created


@pytest.mark.asyncio
async def test_run_stamps_the_marker_when_another_pod_wins_a_create(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """A fresh install boots the API and every worker at once.

    They all bootstrap, so for all but one of them each reserved id is
    created underneath them between the miss and their own create. Counting
    that as an error left the marker unstamped, and an unstamped marker
    reads as a fresh install forever: every later boot baselines the schema
    version instead of running the migrations it skipped.
    """
    from primer.model.except_ import ConflictError
    from primer.model.provider import EmbeddingProvider

    real = storage_provider.get_storage(EmbeddingProvider)

    class LosesTheRace:
        """Stands in for the pod that got there first."""

        def __init__(self, inner):
            self._inner = inner
            self.raced = False

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def get(self, *a, **kw):
            return await self._inner.get(*a, **kw)

        async def create(self, entity, *a, **kw):
            if not self.raced:
                self.raced = True
                await self._inner.create(entity, *a, **kw)
                raise ConflictError(
                    f"EmbeddingProvider with id {entity.id!r} already exists"
                )
            return await self._inner.create(entity, *a, **kw)

    racer = LosesTheRace(real)
    runner = _make_runner(storage_provider, root_dir, embedder_storage=racer)
    result = await runner.run()

    assert racer.raced, "the racing create never fired"
    assert result.errors == [], f"a lost race was recorded as failure: {result.errors}"
    assert RESERVED_HUGGINGFACE_EMBEDDER in result.skipped

    # The marker is the point: without it every later boot looks fresh.
    state = await storage_provider.get_system_state()
    assert state.bootstrap_completed_at is not None


@pytest.mark.asyncio
async def test_installing_an_extra_and_restarting_creates_its_default_rows(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slim boot stamps the marker with the extra-gated rows skipped;
    after the operator installs the extras, the next plain run() (no force) creates them."""
    import primer.common.optional as optional_mod
    from primer.model.provider import CrossEncoderProvider, EmbeddingProvider, SemanticSearchProvider
    from primer.model.workspace import WorkspaceTemplate

    real_find_spec = optional_mod._find_spec
    with monkeypatch.context() as slim:
        slim.setattr(
            optional_mod, "_find_spec",
            lambda name, *a, **k: None if name in ("sentence_transformers", "lancedb") else real_find_spec(name, *a, **k),
        )
        first = await _make_runner(storage_provider, root_dir).run()
    assert first.errors == []
    assert (await storage_provider.get_system_state()).bootstrap_completed_at is not None
    assert await storage_provider.get_storage(EmbeddingProvider).get(RESERVED_HUGGINGFACE_EMBEDDER) is None

    # An operator removed a row that is not extra-gated (direct storage access: the API refuses).
    await storage_provider.get_storage(WorkspaceTemplate).delete(RESERVED_LOCAL_WORKSPACE_TEMPLATE)

    # Extras installed, restart: the marker is set and force is off. (Both extras are faked present so the test does not depend on the host.)
    monkeypatch.setattr(
        optional_mod, "_find_spec",
        lambda name, *a, **k: object() if name in ("sentence_transformers", "lancedb") else real_find_spec(name, *a, **k),
    )
    second = await _make_runner(storage_provider, root_dir).run()
    assert second.errors == []
    assert {RESERVED_HUGGINGFACE_EMBEDDER, RESERVED_LANCE_SSP, RESERVED_HUGGINGFACE_CROSS_ENCODER} <= set(second.created)
    assert await storage_provider.get_storage(EmbeddingProvider).get(RESERVED_HUGGINGFACE_EMBEDDER) is not None
    assert await storage_provider.get_storage(SemanticSearchProvider).get(RESERVED_LANCE_SSP) is not None
    assert await storage_provider.get_storage(CrossEncoderProvider).get(RESERVED_HUGGINGFACE_CROSS_ENCODER) is not None
    # The marker contract is kept: rows that never depended on an extra are not re-created.
    assert RESERVED_LOCAL_WORKSPACE_TEMPLATE not in second.created
    assert await storage_provider.get_storage(WorkspaceTemplate).get(RESERVED_LOCAL_WORKSPACE_TEMPLATE) is None

    # And a third restart is quiet.
    third = await _make_runner(storage_provider, root_dir).run()
    assert third.created == [] and third.errors == []
