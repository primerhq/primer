"""The shared live probe for object-store provider rows."""

import asyncio
from pathlib import Path

import pytest

from primer.object_store.probe import (
    ObjectStoreProbeResult,
    probe_object_store_provider,
    probe_failure_text,
)
from primer.model.artifact import Artifact
from primer.model.except_ import ConfigError
from primer.model.provider import ObjectStoreProvider, S3ObjectStoreConfig, SqliteConfig
from primer.model.storage import OffsetPage
from primer.storage.sqlite import SqliteStorageProvider
from tests.object_store._stores import MemStore


@pytest.fixture
async def sp(tmp_path: Path):
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "probe.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


def _row() -> ObjectStoreProvider:
    return ObjectStoreProvider(id="mem-probe", provider="db", config={})


async def test_a_probe_of_the_database_store_passes_and_leaves_nothing(sp) -> None:
    result = await probe_object_store_provider(_row(), storage_provider=sp)

    assert result == ObjectStoreProbeResult(ok=True)
    assert (await sp.get_storage(Artifact).list(OffsetPage(length=10))).total == 0


async def test_a_probe_that_reads_back_wrong_bytes_names_get_and_cleans_up(sp) -> None:
    store = MemStore(corrupt_reads=True)

    result = await probe_object_store_provider(
        _row(), storage_provider=sp, build=lambda row, storage_provider: store,
    )

    assert (result.ok, result.step) == (False, "get")
    assert store.blobs == {}
    assert store.closed


async def test_a_backend_that_cannot_be_built_names_build(sp) -> None:
    def broken(row, storage_provider):
        raise ConfigError("nope")

    result = await probe_object_store_provider(_row(), storage_provider=sp, build=broken)

    assert (result.ok, result.step, result.error) == (
        False,
        "build",
        "ConfigError: nope",
    )


def test_the_failure_text_masks_the_s3_keys() -> None:
    config = S3ObjectStoreConfig(
        bucket="b",
        access_key="AKIAEXAMPLEKEY1",
        secret_key="secret-example-1",
    )

    text = probe_failure_text(
        RuntimeError("bad AKIAEXAMPLEKEY1 secret-example-1"), config,
    )

    assert text.startswith("RuntimeError: ")
    assert "AKIAEXAMPLEKEY1" not in text
    assert "secret-example-1" not in text
    assert "[REDACTED]" in text


# ---- the draft Test prepares a filesystem root first ---------------------------------------------


def _fs_row(root: Path) -> ObjectStoreProvider:
    return ObjectStoreProvider(id="fs-probe", provider="filesystem", config={"root": str(root)})


async def test_a_draft_probe_prepares_the_root_and_a_saved_row_probe_does_not(sp, tmp_path: Path) -> None:
    from primer.object_store.filesystem import ROOT_MARKER

    saved = await probe_object_store_provider(_fs_row(tmp_path / "new"), storage_provider=sp)
    assert (saved.ok, saved.step) == (False, "initialize") and "does not exist in this process" in saved.error
    assert not (tmp_path / "new").exists(), "a probe without prepare never creates the root"

    draft = await probe_object_store_provider(_fs_row(tmp_path / "new"), storage_provider=sp, prepare=True)

    assert draft == ObjectStoreProbeResult(ok=True)
    assert (tmp_path / "new" / ROOT_MARKER).is_file()
    assert [p for p in (tmp_path / "new").rglob("*") if p.is_file() and p.name != ROOT_MARKER] == [], "the probe object is gone"


async def test_a_root_that_cannot_be_prepared_names_prepare(sp, tmp_path: Path) -> None:
    (tmp_path / "f").write_text("x")

    result = await probe_object_store_provider(_fs_row(tmp_path / "f"), storage_provider=sp, prepare=True)

    assert (result.ok, result.step) == (False, "prepare")
    assert "is not a directory" in result.error


async def test_prepare_on_a_database_row_is_a_plain_probe(sp) -> None:
    assert await probe_object_store_provider(_row(), storage_provider=sp, prepare=True) == ObjectStoreProbeResult(ok=True)


class _SilentAfterPut(MemStore):
    """An endpoint that takes the write and then never answers (a black-holed or silent server), cleanup included."""

    async def get(self, artifact_id: str):
        await asyncio.Event().wait()

    async def delete(self, artifact_id: str) -> None:
        await asyncio.Event().wait()


class _SilentPut(MemStore):
    async def put(self, *, data: bytes, mime_type: str, filename: str | None = None) -> str:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@pytest.mark.parametrize("store_cls,step", [(_SilentPut, "put"), (_SilentAfterPut, "get")])
async def test_a_silent_endpoint_fails_the_probe_at_its_step_within_the_bound(sp, monkeypatch, store_cls, step) -> None:
    """Test and the active-store selection ran the probe inline with the client's retries, so a silent endpoint held the request for
    minutes. The probe is bounded, its cleanup too, and the timeout is reported as the step that hung."""
    import time

    monkeypatch.setattr("primer.object_store.probe.PROBE_TIMEOUT_S", 0.2)
    monkeypatch.setattr("primer.object_store.probe.CLEANUP_TIMEOUT_S", 0.1)
    store = store_cls()
    started = time.monotonic()
    result = await probe_object_store_provider(_row(), storage_provider=sp, build=lambda row, storage_provider: store)
    assert time.monotonic() - started < 2
    assert (result.ok, result.step) == (False, step)
    assert "no answer within 0.2s" in result.error
    assert store.closed


async def test_a_store_raising_its_own_timeout_error_is_reported_as_that_error(sp) -> None:
    class _Raises(MemStore):
        async def put(self, *, data: bytes, mime_type: str, filename: str | None = None) -> str:
            raise TimeoutError("socket timed out")

    result = await probe_object_store_provider(_row(), storage_provider=sp, build=lambda row, storage_provider: _Raises())
    assert (result.ok, result.step, result.error) == (False, "put", "TimeoutError: socket timed out")
