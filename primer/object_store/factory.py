"""Build a live ``ObjectStore`` from an ``ObjectStoreProvider`` row."""

from __future__ import annotations

from collections.abc import Callable

from primer.common.optional import require_extra
from primer.int.object_store import ObjectStore
from primer.int.storage_provider import StorageProvider
from primer.model.except_ import ConfigError
from primer.model.provider import (
    ObjectStoreProvider,
    ObjectStoreProviderType,
)

#: Reserved id of the default (database) provider, defined in a leaf module so ``checks.py`` needs no ``primer.api``
#: import (a cycle).
from primer.model.providers.object_store import DEFAULT_OBJECT_STORE_ID, LOCAL_OBJECT_STORE_ID


def _build_db(row: ObjectStoreProvider, storage_provider: StorageProvider) -> ObjectStore:
    del row  # the DB backend keeps the bytes in the deployment's own storage; its config has nothing to read
    from primer.object_store.db import DbObjectStore

    return DbObjectStore(storage_provider)


def _build_filesystem(row: ObjectStoreProvider, storage_provider: StorageProvider) -> ObjectStore:
    del storage_provider  # the files live under the row's root, not in the deployment's storage
    from primer.object_store.filesystem import FilesystemObjectStore

    # Building does no IO: ``initialize`` checks the root (and its marker) in the process that uses the store.
    return FilesystemObjectStore(row.config.root, start_empty=row.id == LOCAL_OBJECT_STORE_ID)


def _build_s3(row: ObjectStoreProvider, storage_provider: StorageProvider) -> ObjectStore:
    del storage_provider  # the objects live in the row's bucket, not in the deployment's storage
    require_extra("s3", "the S3 object store")
    from primer.object_store.s3 import S3ObjectStore

    # Building does no IO and imports no aiobotocore: ``initialize`` opens the client. A half pair of keys is refused here (ConfigError).
    return S3ObjectStore(row.config)


#: The builder of each kind ``build_object_store`` can construct: every kind the enum names. A backend ships by adding its builder here.
_BUILDERS: dict[ObjectStoreProviderType, Callable[[ObjectStoreProvider, StorageProvider], ObjectStore]] = {
    ObjectStoreProviderType.DB: _build_db,
    ObjectStoreProviderType.FILESYSTEM: _build_filesystem,
    ObjectStoreProviderType.S3: _build_s3,
}

#: The kinds that have a builder. The reserved default must still stay ``db`` (``primer/object_store/checks.py``).
BUILDABLE_KINDS: frozenset[ObjectStoreProviderType] = frozenset(_BUILDERS)


def build_object_store(
    row: ObjectStoreProvider, *, storage_provider: StorageProvider,
) -> ObjectStore:
    """Build the store of a row's kind. An S3 row raises ``ConfigError`` without the ``s3`` extra or with one key only,
    and a kind with no builder raises it too.
    """
    builder = _BUILDERS.get(row.provider)
    if builder is None:
        raise ConfigError(
            f"object store backend {row.provider.value!r} is not implemented"
        )
    return builder(row, storage_provider)


__all__ = ["BUILDABLE_KINDS", "DEFAULT_OBJECT_STORE_ID", "build_object_store"]
