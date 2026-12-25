"""The routing artifact store behind ``ArtifactStorageRegistry.get_default()``.

``put`` writes to the ACTIVE provider (read on every put), then records an :class:`ArtifactLocation` (not for database
backends) after the bytes and before the id is returned. It re-reads the provider row: if it is gone or moved, the put
is undone with a 409 (a change landing after that re-read can still slip through). ``get`` and ``delete`` follow the
record; an id without one goes to ``fallback``, a direct database store, never a registry lookup. Stores ``resolve``
returns are handed back through ``release``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, ClassVar

from primer.int.artifact_storage import ArtifactBlob, ArtifactStorage
from primer.model.artifact import ArtifactLocation
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.providers.artifact import (
    ACTIVE_ARTIFACT_STORAGE_CONFIG_ID,
    DEFAULT_ARTIFACT_PROVIDER_ID,
    ActiveArtifactStorageConfig,
)
from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value

if TYPE_CHECKING:
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider
    from primer.model.provider import ArtifactStorageProvider

logger = logging.getLogger(__name__)


class RoutingArtifactStorage(ArtifactStorage):
    """Route puts to the active provider, and reads and deletes to the recorded one.

    ``resolve`` and ``release`` are the registry's (``release`` may be ``None``); ``providers`` is re-read to confirm a
    provider still exists, since ``resolve`` may answer from a cache. ``fallback`` is never released.
    """

    # The router writes the records itself. A router wrapped in another router would find its ids by itself, so it never asks for one.
    needs_location_record: ClassVar[bool] = False

    def __init__(
        self,
        *,
        resolve: Callable[[str], Awaitable[ArtifactStorage]],
        fallback: ArtifactStorage,
        locations: "Storage[ArtifactLocation]",
        active_config: "Storage[ActiveArtifactStorageConfig]",
        providers: "Storage[ArtifactStorageProvider]",
        default_provider_id: str = DEFAULT_ARTIFACT_PROVIDER_ID,
        release: Callable[[ArtifactStorage], Awaitable[None]] | None = None,
    ) -> None:
        self._resolve = resolve
        self._release = release
        self._fallback = fallback
        self._locations = locations
        self._providers = providers
        self._active_config = active_config
        self._default_provider_id = default_provider_id

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def active_provider_id(self) -> str:
        """The provider new artifacts go to: the singleton row's choice, else the reserved default. One row read, never cached."""
        row = await self._active_config.get(ACTIVE_ARTIFACT_STORAGE_CONFIG_ID)
        return row.provider_id if row is not None else self._default_provider_id

    async def put(self, *, data: bytes, mime_type: str, filename: str | None = None) -> str:
        provider_id = await self.active_provider_id()
        if provider_id == self._default_provider_id:
            return await self._put_to(self._fallback, provider_id, data=data, mime_type=mime_type, filename=filename)
        # An active provider that cannot be resolved fails the write. Falling back to the database would put the file somewhere the operator did not pick.
        store = await self._resolve(provider_id)
        try:
            return await self._put_to(store, provider_id, data=data, mime_type=mime_type, filename=filename)
        finally:
            await self._hand_back(store)

    async def _put_to(self, store: ArtifactStorage, provider_id: str, *, data: bytes, mime_type: str, filename: str | None) -> str:
        artifact_id = await store.put(data=data, mime_type=mime_type, filename=filename)
        if store.needs_location_record:
            try:
                await self._locations.create(ArtifactLocation(id=artifact_id, provider_id=provider_id))
                row = await self._providers.get(provider_id)
                if row is None:
                    raise ConflictError(
                        f"artifact store {provider_id!r} was deleted while this upload was being written, so nothing was stored; "
                        "try again: new uploads go to the active artifact store"
                    )
                if not store.serves(row):
                    raise ConflictError(
                        f"artifact store {provider_id!r} was moved to another location while this upload was being written, so nothing was "
                        "stored; try again: new uploads go to the active artifact store"
                    )
            except (Exception, asyncio.CancelledError):
                # The id was never returned, so remove the bytes. The record is removed too: an insert that committed
                # before the failure would block every delete and move of the provider.
                await self._discard(store, provider_id, artifact_id)
                raise
        return artifact_id

    async def get(self, artifact_id: str) -> ArtifactBlob | None:
        record = await self._locations.get(artifact_id)
        if record is None:
            return await self._fallback.get(artifact_id)
        store = await self._recorded_store(artifact_id, record)
        if store is None:
            return None
        try:
            return await store.get(artifact_id)
        finally:
            await self._hand_back(store)

    async def delete(self, artifact_id: str) -> None:
        record = await self._locations.get(artifact_id)
        if record is None:
            await self._fallback.delete(artifact_id)
            return
        store = await self._recorded_store(artifact_id, record)
        if store is None:
            return
        try:
            # The bytes first, then the record: a delete that fails in the store keeps the record, so the artifact is still found and the delete can be retried.
            await store.delete(artifact_id)
        finally:
            await self._hand_back(store)
        with contextlib.suppress(NotFoundError):
            await self._locations.delete(artifact_id)

    async def _hand_back(self, store: ArtifactStorage) -> None:
        """Give a resolved store back to its owner (``release``). A failure is logged, never raised: the call it served is decided."""
        if self._release is None:
            return
        try:
            await self._release(store)
        except Exception as exc:  # noqa: BLE001 - best effort: the outcome of the call is already decided
            logger.warning("handing back an artifact store after use failed: %s", exc)

    async def _recorded_store(self, artifact_id: str, record: ArtifactLocation) -> ArtifactStorage | None:
        """The backend that holds a recorded artifact, or ``None`` (logged) when its provider row is gone."""
        try:
            return await self._resolve(record.provider_id)
        except NotFoundError:
            logger.warning("artifact %s is recorded on provider %r, which does not exist", artifact_id, record.provider_id)
            return None

    async def _discard(self, store: ArtifactStorage, provider_id: str, artifact_id: str) -> None:
        """Undo a failed put: its location record, if written, and its bytes, each best effort."""
        try:
            await self._locations.delete(artifact_id)
        except NotFoundError:
            pass                                    # the usual case: the record was never written
        except Exception as exc:  # noqa: BLE001 - best effort: the failure the caller needs to see is the put's own
            logger.warning(
                "the put of artifact %s on provider %r failed, and removing its location record also failed: %s",
                artifact_id, provider_id, exc,
            )
        try:
            await store.delete(artifact_id)
        except Exception as exc:  # noqa: BLE001 - best effort: the failure the caller needs to see is the put's own
            logger.warning(
                "the put of artifact %s on provider %r failed, and removing its bytes also failed: %s",
                artifact_id, provider_id, exc,
            )


async def count_artifacts_held(storage_provider: "StorageProvider", provider_id: str) -> int:
    """How many artifacts ``provider_id`` holds, by its indexed field. Database providers write no records, so count
    zero.
    """
    held = Predicate(left=FieldRef(name="provider_id"), op=Op.EQ, right=Value(value=provider_id))
    page = await storage_provider.get_storage(ArtifactLocation).find(held, OffsetPage(offset=0, length=1))
    return page.total or 0


__all__ = ["RoutingArtifactStorage", "count_artifacts_held"]
