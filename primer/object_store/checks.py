"""Pre-write checks for ``ObjectStoreProvider`` rows, shared by the REST route and the system tools.

The reserved default row must stay ``db``: artifacts without a location record are read from a direct database store.
This module must not import ``primer.api`` (an import cycle through ``primer.toolset.system``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from primer.object_store.filesystem import check_root, prepare_root
from primer.object_store.routing import count_artifacts_held
from primer.common.entity_checks import EntityCheckError
from primer.int.object_store import ObjectStore
from primer.model.artifact import ArtifactLocation
from primer.model.except_ import ConfigError
from primer.int.storage_provider import StorageProvider
from primer.model.provider import ObjectStoreProvider, ObjectStoreProviderType, S3ObjectStoreConfig
from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
from primer.model.providers.object_store import (
    ACTIVE_OBJECT_STORE_CONFIG_ID,
    DEFAULT_OBJECT_STORE_ID,
    LOCAL_OBJECT_STORE_ID,
    S3_KEYS_INCOMPLETE_MESSAGE,
    ActiveObjectStoreConfig,
)

logger = logging.getLogger(__name__)

#: Seconds the live probe (and the update check's verification read) may take, and each cleanup step after a failure; a
#: silent endpoint would otherwise hold the request for the client's retries.
PROBE_TIMEOUT_S = 20.0
CLEANUP_TIMEOUT_S = 5.0


def check_object_store_provider_write(entity: ObjectStoreProvider) -> None:
    """Refuse making the reserved database row another kind, and an S3 row with one key without the other.

    On an update it runs after the served masks are restored, so a kept mask counts as the stored key.
    """
    if entity.id == DEFAULT_OBJECT_STORE_ID and entity.provider is not ObjectStoreProviderType.DB:
        raise EntityCheckError(
            "validation",
            f"{DEFAULT_OBJECT_STORE_ID!r} is the database store that every artifact without a location record is read from, so its provider must "
            f"stay 'db', not {entity.provider.value!r}; register another provider and select it with PUT /v1/object_store_active_config or "
            "system::set_active_object_store",
            code="object_store_default_must_be_db",
            field="provider",
        )
    if entity.provider is ObjectStoreProviderType.S3:
        missing = entity.config.missing_key()
        if missing is not None:
            raise EntityCheckError("validation", S3_KEYS_INCOMPLETE_MESSAGE, code="object_store_s3_keys_incomplete", field=f"config.{missing}")


async def check_object_store_provider_delete(storage_provider: StorageProvider, provider_id: str) -> None:
    """Refuse deletion of the provider currently selected for new writes."""
    active = await storage_provider.get_storage(ActiveObjectStoreConfig).get(ACTIVE_OBJECT_STORE_CONFIG_ID)
    if active is not None and active.provider_id == provider_id:
        raise EntityCheckError(
            "conflict",
            "currently the active object store; select another store first",
            code="cascade_blocked",
            extra={"referenced_by": ACTIVE_OBJECT_STORE_CONFIG_ID},
        )
    count = await count_artifacts_held(storage_provider, provider_id)
    if count:
        raise EntityCheckError(
            "conflict",
            f"object store provider {provider_id!r} still holds {count} artifact(s), and they are read from it; it can be deleted once they are gone",
            code="object_store_provider_holds_artifacts",
            extra={"count": count},
        )


def _moved_field(entity: ObjectStoreProvider, existing: ObjectStoreProvider) -> str | None:
    """The first location field the edit changes that no verification can allow (the kind, a filesystem root, an S3 bucket or prefix), or ``None``."""
    if entity.provider is not existing.provider:
        return "provider"
    if entity.provider is ObjectStoreProviderType.FILESYSTEM and entity.config.root != existing.config.root:
        return "config.root"
    if entity.provider is ObjectStoreProviderType.S3:
        for name in S3ObjectStoreConfig.LOCATION_FIELDS:
            if name not in S3ObjectStoreConfig.VERIFIABLE_FIELDS and getattr(entity.config, name) != getattr(existing.config, name):
                return f"config.{name}"
    return None


def _relocated_field(entity: ObjectStoreProvider, existing: ObjectStoreProvider) -> str | None:
    """The first S3 endpoint or region change of the edit (the location fields that may still reach the same objects), or ``None``."""
    if entity.provider is ObjectStoreProviderType.S3 and existing.provider is ObjectStoreProviderType.S3:
        for name in S3ObjectStoreConfig.VERIFIABLE_FIELDS:
            if getattr(entity.config, name) != getattr(existing.config, name):
                return f"config.{name}"
    return None


async def _new_settings_reach_the_objects(
    storage_provider: StorageProvider, entity: ObjectStoreProvider, build: Callable[..., ObjectStore] | None,
) -> bool:
    """Whether a store built from the NEW row can see one artifact the provider holds, by a metadata read within
    ``PROBE_TIMEOUT_S``. The temporary store is closed.
    """
    from primer.object_store.factory import build_object_store

    held = Predicate(left=FieldRef(name="provider_id"), op=Op.EQ, right=Value(value=entity.id))
    page = await storage_provider.get_storage(ArtifactLocation).find(held, OffsetPage(offset=0, length=1))
    if not page.items:
        return True                                   # nothing to look for: the count raced to zero
    store = None
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_S):
            store = (build or build_object_store)(entity, storage_provider=storage_provider)
            await store.initialize()
            return bool(await store.exists(page.items[0].id))
    except Exception:  # noqa: BLE001 - every failure to read is a failure to reach the objects
        logger.info("object store provider %r: the new settings could not read a held artifact", entity.id, exc_info=True)
        return False
    finally:
        if store is not None:
            try:
                async with asyncio.timeout(CLEANUP_TIMEOUT_S):
                    await store.aclose()
            except Exception:  # noqa: BLE001 - the answer is already decided
                logger.warning("object store provider %r: closing the verification store failed", entity.id, exc_info=True)


async def check_object_store_provider_update(
    storage_provider: StorageProvider,
    entity: ObjectStoreProvider,
    existing: ObjectStoreProvider,
    *,
    build: Callable[..., ObjectStore] | None = None,
) -> None:
    """Refuse a location change while artifacts still name the row.

    A bucket, prefix, root or kind change is refused outright; an S3 endpoint or region change unless the new settings
    can read one of those artifacts.
    """
    field = _moved_field(entity, existing)
    verify = field is None
    if verify:
        field = _relocated_field(entity, existing)
    if field is None:
        return
    count = await count_artifacts_held(storage_provider, entity.id)
    if not count:
        return
    if verify and await _new_settings_reach_the_objects(storage_provider, entity, build):
        return
    message = (
        f"object store provider {entity.id!r} holds {count} artifact(s), and the new {field.removeprefix('config.')} cannot see them (a read of one from the "
        "new settings failed); changing it would leave them unreadable. Register a new provider and select it as the active store instead"
        if verify else
        f"object store provider {entity.id!r} holds {count} artifact(s) at its current location; changing {field} would leave them unreadable. "
        "Register a new provider and select it as the active store instead"
    )
    raise EntityCheckError("conflict", message, code="object_store_provider_holds_artifacts", field=field, extra={"count": count})


def filesystem_root_is_new(entity: ObjectStoreProvider, existing: ObjectStoreProvider | None) -> bool:
    """Whether ``entity`` names a filesystem root that ``existing`` did not (a create, or a kind or root change). Only a
    new root is prepared.
    """
    if entity.provider is not ObjectStoreProviderType.FILESYSTEM:
        return False
    return not (
        existing is not None
        and existing.provider is ObjectStoreProviderType.FILESYSTEM
        and existing.config.root == entity.config.root
    )


async def prepare_object_store_provider(entity: ObjectStoreProvider, existing: ObjectStoreProvider | None = None) -> None:
    """Prepare or check a filesystem row's location before it is written; other kinds do nothing.

    A new root is created and given its marker; an unchanged one is only checked, so a re-save handled by a pod without
    the shared volume never marks its own empty mount. A refusal is ``object_store_root_unusable``. Callers run this LAST,
    so a write another check refuses prepares nothing.
    """
    if entity.provider is not ObjectStoreProviderType.FILESYSTEM:
        return
    new_root = filesystem_root_is_new(entity, existing)
    if new_root and entity.id == LOCAL_OBJECT_STORE_ID:
        # That row alone starts again with an empty folder when its folder is gone, which on a shared volume that is not
        # mounted would put files on one server's own disk.
        raise EntityCheckError(
            "validation",
            f"{LOCAL_OBJECT_STORE_ID!r} is the store primer made for its own folder on this machine; register another provider for a "
            "folder of your choice and select that one",
            code="object_store_local_is_reserved",
            field="config.root" if existing is not None else "id",
        )
    step = prepare_root if new_root else check_root
    try:
        await asyncio.to_thread(step, entity.config.root)
    except ConfigError as exc:
        raise EntityCheckError("validation", str(exc), code="object_store_root_unusable", field="config.root") from exc


__all__ = [
    "check_object_store_provider_delete",
    "check_object_store_provider_update",
    "check_object_store_provider_write",
    "filesystem_root_is_new",
    "prepare_object_store_provider",
]
