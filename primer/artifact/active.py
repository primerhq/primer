"""Read and replace the singleton active artifact-storage setting."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from primer.artifact.probe import ArtifactProbeResult, probe_artifact_provider
from primer.common.entity_checks import EntityCheckError
from primer.int.storage_provider import StorageProvider
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.provider import ArtifactStorageProvider
from primer.model.providers.artifact import ACTIVE_ARTIFACT_STORAGE_CONFIG_ID, ActiveArtifactStorageConfig
from primer.storage import raw_generation
from primer.storage.cas import patch_if_checked

Probe = Callable[..., Awaitable[ArtifactProbeResult]]


async def read_active_artifact_store(storage_provider: StorageProvider) -> ActiveArtifactStorageConfig:
    """Return the stored selection, or the database default when absent."""
    storage = storage_provider.get_storage(ActiveArtifactStorageConfig)
    row = await storage.get(ACTIVE_ARTIFACT_STORAGE_CONFIG_ID)
    return row or ActiveArtifactStorageConfig(id=ACTIVE_ARTIFACT_STORAGE_CONFIG_ID)


def _selection_changed() -> EntityCheckError:
    return EntityCheckError(
        "conflict",
        "the active artifact store was changed by someone else while this one was being checked; read it again and retry",
        code="active_artifact_store_changed",
        field="provider_id",
    )


async def set_active_artifact_store(
    storage_provider: StorageProvider,
    provider_id: str,
    *,
    probe: Probe | None = None,
) -> ActiveArtifactStorageConfig:
    """Probe a provider and select it for all new artifact writes.

    The row is re-read after the probe and the selection is compare-and-set against the one read before it, so a delete
    or another selection meanwhile is a 409 (the same provider selected is fine). A delete whose check ran before the
    write can still slip in.
    """
    providers = storage_provider.get_storage(ArtifactStorageProvider)
    provider = await providers.get(provider_id)
    if provider is None:
        raise EntityCheckError(
            "validation",
            f"artifact store {provider_id!r} does not exist",
            code="unknown_provider_id",
            field="provider_id",
        )
    storage = storage_provider.get_storage(ActiveArtifactStorageConfig)
    before = await storage.get(ACTIVE_ARTIFACT_STORAGE_CONFIG_ID)
    result = await (probe or probe_artifact_provider)(provider, storage_provider=storage_provider)
    if not result.ok:
        raise EntityCheckError(
            "validation",
            f"artifact store {provider_id!r} failed its check at {result.step}: {result.error}",
            code="artifact_store_unusable",
            field="provider_id",
            extra={"step": result.step},
        )
    if await providers.get(provider_id) is None:
        raise EntityCheckError(
            "conflict",
            f"artifact store {provider_id!r} was deleted while it was being checked; the active store is unchanged",
            code="artifact_store_deleted",
            field="provider_id",
        )

    written: ActiveArtifactStorageConfig | None = None
    if before is None:
        try:
            return await storage.create(ActiveArtifactStorageConfig(id=ACTIVE_ARTIFACT_STORAGE_CONFIG_ID, provider_id=provider_id))
        except ConflictError:
            pass                                    # someone made the first selection meanwhile: see what it says
    else:
        try:
            written = await patch_if_checked(
                storage,
                ACTIVE_ARTIFACT_STORAGE_CONFIG_ID,
                {"provider_id": provider_id},
                where={"provider_id": [raw_generation(before, "provider_id")]},
            )
        except NotFoundError:
            written = None
    if written is not None:
        return written
    current = await storage.get(ACTIVE_ARTIFACT_STORAGE_CONFIG_ID)
    if current is not None and current.provider_id == provider_id:
        return current
    raise _selection_changed()


__all__ = ["read_active_artifact_store", "set_active_artifact_store"]
