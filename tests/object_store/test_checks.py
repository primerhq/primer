"""The shared pre-write check for object-store providers. The REST route and the system tools both run it, on a create and on an
update; this pins the rule itself, the factory list it reads, and that the check and the system toolset import on their own."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import primer
from primer.api.registries.object_store_registry import DEFAULT_OBJECT_STORE_ID
from primer.common.entity_checks import EntityCheckError
from primer.model.provider import ObjectStoreProvider, ObjectStoreProviderType
from primer.model.providers.object_store import LOCAL_OBJECT_STORE_ID
from primer.object_store.checks import prepare_object_store_provider
from primer.object_store.filesystem import prepare_root


def _row(provider: str, *, id: str = DEFAULT_OBJECT_STORE_ID) -> ObjectStoreProvider:  # noqa: A002
    # The root is never touched: building a filesystem store does no IO, and nothing here prepares or initializes one.
    config = {"db": {}, "filesystem": {"root": "/nonexistent/primer-artifacts"}, "s3": {"bucket": "b"}}[provider]
    return ObjectStoreProvider.model_validate({"id": id, "provider": provider, "config": config})


def _check(entity: ObjectStoreProvider) -> None:
    from primer.object_store.checks import check_object_store_provider_write

    check_object_store_provider_write(entity)


@pytest.mark.parametrize("kind", [k.value for k in ObjectStoreProviderType if k is not ObjectStoreProviderType.DB])
def test_the_default_must_stay_db(kind) -> None:
    with pytest.raises(EntityCheckError) as info:
        _check(_row(kind))

    assert (info.value.kind, info.value.field, info.value.code) == ("validation", "provider", "object_store_default_must_be_db")
    assert repr(kind) in info.value.message and DEFAULT_OBJECT_STORE_ID in info.value.message


def test_the_default_may_name_db() -> None:
    """The rule reads only the row being written, not the stored one: a create of a missing default and a PUT back to ``db`` that repairs a
    default switched earlier are the same accepted write."""
    _check(_row("db"))


def test_any_other_row_is_unrestricted() -> None:
    _check(_row("filesystem", id="asp-spare"))
    _check(_row("s3", id="asp-spare"))


def test_the_buildable_set_is_the_one_the_factory_dispatches_on(monkeypatch) -> None:
    """The guard reads the factory's own list, so the day a backend ships it is allowed without a second edit.

    Every optional extra reads as installed here: a kind whose extra is missing is refused for that reason (``require_extra``), which is not the
    same as having no builder. Building imports nothing optional (the S3 store imports aiobotocore in ``initialize``)."""
    from primer.object_store.factory import BUILDABLE_KINDS, build_object_store
    from primer.model.except_ import ConfigError

    monkeypatch.setattr("primer.common.optional._find_spec", lambda name: object())
    for kind in ("db", "filesystem", "s3"):
        row = _row(kind)
        try:
            build_object_store(row, storage_provider=None)  # type: ignore[arg-type]
            built = True
        except ConfigError:
            built = False
        assert (row.provider in BUILDABLE_KINDS) is built, kind


def test_a_new_buildable_kind_must_not_relax_the_reserved_database_rule() -> None:
    """A new backend must extend the tests above while the reserved row remains the database fallback.

    Every kind the enum names builds, and
    ``test_the_default_must_stay_db`` refuses every kind but ``db`` for the reserved row (its params are read from the enum). A new kind joins
    both by being added to the enum and given a builder."""
    from primer.object_store.factory import BUILDABLE_KINDS

    assert BUILDABLE_KINDS == set(ObjectStoreProviderType), (
        "the buildable set no longer matches the enum; keep test_the_default_must_stay_db covering every non-db kind "
        "without relaxing the reserved row's database-only rule"
    )


def test_each_buildable_kind_builds_its_own_backend(monkeypatch) -> None:
    """Building SOMETHING is not enough: a ``filesystem`` row that built the DB backend would store its bytes in the database and pass the test
    above. A kind that becomes buildable must name its backend class here. (The ``s3`` extra reads as installed, as in the test above.)"""
    from primer.object_store.db import DbObjectStore
    from primer.object_store.factory import BUILDABLE_KINDS, build_object_store
    from primer.object_store.filesystem import FilesystemObjectStore
    from primer.object_store.s3 import S3ObjectStore

    monkeypatch.setattr("primer.common.optional._find_spec", lambda name: object())
    backend_of = {
        ObjectStoreProviderType.DB: DbObjectStore,
        ObjectStoreProviderType.FILESYSTEM: FilesystemObjectStore,
        ObjectStoreProviderType.S3: S3ObjectStore,
    }

    assert BUILDABLE_KINDS == set(backend_of), "a kind became buildable without its backend class pinned here"
    for kind, backend in backend_of.items():
        assert type(build_object_store(_row(kind.value), storage_provider=None)) is backend, kind  # type: ignore[arg-type]


def test_a_built_filesystem_store_uses_the_rows_root() -> None:
    from primer.object_store.factory import build_object_store

    store = build_object_store(_row("filesystem", id="fs-1"), storage_provider=None)  # type: ignore[arg-type]

    assert store.root == "/nonexistent/primer-artifacts"


# ---- preparing a filesystem root on a create or an edit ------------------------------------------


async def test_prepare_maps_an_unusable_root_to_config_root(tmp_path) -> None:
    from primer.object_store.checks import prepare_object_store_provider

    (tmp_path / "f").write_text("x")
    row = ObjectStoreProvider(id="fs-1", provider="filesystem", config={"root": str(tmp_path / "f")})

    with pytest.raises(EntityCheckError) as info:
        await prepare_object_store_provider(row)

    assert (info.value.kind, info.value.code, info.value.field) == ("validation", "object_store_root_unusable", "config.root")
    assert info.value.tool_message().startswith("config.root: object store folder ") and "is not a directory" in info.value.message


async def test_prepare_writes_the_marker_of_a_filesystem_root(tmp_path) -> None:
    from primer.object_store.checks import prepare_object_store_provider
    from primer.object_store.filesystem import ROOT_MARKER

    await prepare_object_store_provider(ObjectStoreProvider(id="fs-1", provider="filesystem", config={"root": str(tmp_path / "r")}))

    assert (tmp_path / "r" / ROOT_MARKER).is_file()


async def test_prepare_runs_off_the_event_loop(tmp_path, monkeypatch) -> None:
    import threading

    from primer.object_store import checks

    seen: list[int] = []
    real = checks.prepare_root

    def spy(root: str) -> None:
        seen.append(threading.get_ident())
        real(root)

    monkeypatch.setattr(checks, "prepare_root", spy)

    await checks.prepare_object_store_provider(ObjectStoreProvider(id="fs-1", provider="filesystem", config={"root": str(tmp_path / "r")}))

    assert len(seen) == 1 and seen[0] != threading.get_ident()


def test_only_a_new_filesystem_root_is_prepared() -> None:
    """A create, a kind change or a root change prepares; the root a stored row already names is only checked."""
    from primer.object_store.checks import filesystem_root_is_new

    fs = _row("filesystem", id="fs-1")
    moved = ObjectStoreProvider(id="fs-1", provider="filesystem", config={"root": "/nonexistent/elsewhere"})
    db = _row("db", id="fs-1")

    assert filesystem_root_is_new(fs, None)
    assert filesystem_root_is_new(fs, db)
    assert filesystem_root_is_new(moved, fs)
    assert not filesystem_root_is_new(fs, fs)
    assert not filesystem_root_is_new(db, fs), "a row that is not a filesystem row has no root to prepare"


async def test_an_update_that_keeps_the_root_checks_it_and_never_prepares(tmp_path, monkeypatch) -> None:
    from primer.object_store import checks

    monkeypatch.setattr(checks, "prepare_root", lambda root: pytest.fail("an unchanged root is never prepared"))
    (tmp_path / "bare").mkdir()
    row = ObjectStoreProvider(id="fs-1", provider="filesystem", config={"root": str(tmp_path / "bare")})

    with pytest.raises(EntityCheckError) as info:
        await checks.prepare_object_store_provider(row, row)

    assert (info.value.code, info.value.field) == ("object_store_root_unusable", "config.root")
    assert list((tmp_path / "bare").iterdir()) == []


@pytest.mark.parametrize("kind", ["db", "s3"])
async def test_prepare_does_nothing_for_another_kind(kind, monkeypatch) -> None:
    from primer.object_store import checks

    monkeypatch.setattr(checks, "prepare_root", lambda root: pytest.fail("only a filesystem row is prepared"))
    monkeypatch.setattr(checks, "check_root", lambda root: pytest.fail("only a filesystem row is checked"))

    await checks.prepare_object_store_provider(_row(kind, id="other"))


# ---- the check and the system toolset import on their own ----------------------------------------

_ROOT = Path(primer.__file__).resolve().parents[1]


def _in_a_fresh_interpreter(code: str) -> subprocess.CompletedProcess[str]:
    """Run ``code`` in a new interpreter on the tree this process imported, so the import order is the one ``code`` makes, not the sweep's."""
    pythonpath = os.pathsep.join(path for path in (str(_ROOT), os.environ.get("PYTHONPATH")) if path)
    return subprocess.run(
        [sys.executable, "-c", code], cwd=_ROOT, env={**os.environ, "PYTHONPATH": pythonpath}, capture_output=True, text=True, timeout=180,
    )


@pytest.mark.parametrize("module", ["primer.object_store.checks", "primer.toolset.system"])
def test_the_module_imports_first_in_a_fresh_interpreter(module) -> None:
    """The check imported ``primer.api`` and ``primer.toolset.system`` imports the check, so a process whose first primer import was either module
    went primer.api -> primer.api.app -> primer.toolset.system (half initialised) and raised ImportError. Five test modules failed to collect when
    run alone. The sweep hides it: something imports ``primer.api.app`` before it collects them, and so does the CLI."""
    done = _in_a_fresh_interpreter(f"import {module}")

    assert done.returncode == 0, done.stderr[-3000:]


def test_the_check_loads_nothing_from_the_api_package() -> None:
    """``primer.object_store`` does not import ``primer.api``: the default id lives in ``primer/object_store/factory.py`` and the registry re-exports it."""
    done = _in_a_fresh_interpreter(
        "import sys, primer.object_store.checks; print(sorted(m for m in sys.modules if m.split('.')[:2] == ['primer', 'api']))",
    )

    assert done.returncode == 0, done.stderr[-3000:]
    assert done.stdout.strip() == "[]", done.stdout


async def test_the_local_store_keeps_its_id_and_its_folder(tmp_path: Path) -> None:
    """It alone starts again with an empty folder, so it must never name a volume an admin shares between servers."""
    def local(root: str) -> ObjectStoreProvider:
        return ObjectStoreProvider(id=LOCAL_OBJECT_STORE_ID, provider="filesystem", config={"root": str(tmp_path / root)})

    for entity, existing, field in ((local("new"), None, "id"), (local("moved"), local("old"), "config.root")):
        with pytest.raises(EntityCheckError) as info:
            await prepare_object_store_provider(entity, existing)
        assert (info.value.code, info.value.field) == ("object_store_local_is_reserved", field)
    assert list(tmp_path.iterdir()) == []

    prepare_root(str(tmp_path / "old"))
    await prepare_object_store_provider(local("old"), local("old"))
