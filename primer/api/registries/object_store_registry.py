"""Per-row ObjectStore registry, built lazily and invalidated across processes over the bus.

Consumers use :meth:`ObjectStoreRegistry.get_default` for message attachments and
:meth:`ObjectStoreRegistry.get_files` for files kept with a workspace, both the routing store
(:class:`primer.object_store.routing.RoutingObjectStore`). The active-store setting is not cached, so only provider-row
evictions are published.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from primer.object_store.routing import RoutingObjectStore
from primer.int.coordinator import InvalidationTopic
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity

# The reserved id of the auto-seeded DB provider, defined in ``primer.model.providers.object_store`` because
# ``primer.object_store`` must not import ``primer.api``.
from primer.object_store.factory import DEFAULT_OBJECT_STORE_ID

if TYPE_CHECKING:
    from primer.int.object_store import ObjectStore
    from primer.int.coordinator import InvalidationBus, InvalidationSubscription
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider
    from primer.model.provider import ObjectStoreProvider


logger = logging.getLogger(__name__)


class ObjectStoreRegistry:
    """Cache + lifecycle for per-row ObjectStore instances."""

    def __init__(
        self,
        *,
        storage: "Storage",
        storage_provider: "StorageProvider",
        default_provider_id: str = DEFAULT_OBJECT_STORE_ID,
        factory: "Callable[[ObjectStoreProvider, StorageProvider], ObjectStore] | None" = None,
        secret_provider: "SecretProvider | None" = None,
    ) -> None:
        self._storage = storage
        self._storage_provider = storage_provider
        self._default_provider_id = default_provider_id
        self._factory = factory or _default_factory
        self._secret_provider = secret_provider
        self._instances: dict[str, "ObjectStore"] = {}
        self._lock = asyncio.Lock()
        self._routing: RoutingObjectStore | None = None
        self._files: RoutingObjectStore | None = None
        # Bumped by every eviction and flush: ``get_provider`` will not cache an instance built from a row read before
        # it.
        self._generation = 0
        self._invalidation_bus: "InvalidationBus | None" = None
        self._invalidation_subs: list["InvalidationSubscription"] = []
        # Every ``get_provider`` takes a lease and ``release_provider`` returns it; a store is closed only with no
        # lease, so a call in flight never loses it.
        self._leases: dict["ObjectStore", int] = {}
        # Stores dropped from the cache (evicted, flushed, or built while an eviction raced the build) that are still leased. Each is closed when
        # its last lease is returned, or at ``aclose``.
        self._retired: set["ObjectStore"] = set()
        # Closes the synchronous flush could not await (an idle flushed store); ``aclose`` waits for them.
        self._closing: set[asyncio.Task[None]] = set()

    async def get_provider(self, provider_id: str) -> "ObjectStore":
        """The row's live ObjectStore, cached per id, with a LEASE the caller returns via :meth:`release_provider`.

        A leased store stays open even if evicted or flushed (it closes on the last release); one built while an
        eviction raced is retired from birth.
        """
        async with self._lock:
            cached = self._instances.get(provider_id)
            if cached is not None:
                self._take_lease(cached)
                return cached

        generation = self._generation
        row = await self._storage.get(provider_id)
        if row is None:
            from primer.model.except_ import NotFoundError

            raise NotFoundError(
                f"ObjectStoreProvider {provider_id!r} does not exist"
            )
        # Credential fields may hold ${secret:NAME}; the build is the one moment the value is known.
        row = await resolve_row(
            row, self._secret_provider,
            identity=await referrer_identity(row, self._storage_provider, site=f"object store provider {provider_id!r}"),
            site=f"object store provider {provider_id!r}",
        )
        provider = self._factory(row, self._storage_provider)
        await provider.initialize()

        async with self._lock:
            winner = self._instances.get(provider_id)
            if winner is not None:
                close_loser = provider
                provider = winner
            else:
                close_loser = None
                # An eviction or flush landed mid-build: this caller gets the instance, but it is never cached and
                # closes on its release.
                if self._generation == generation:
                    self._instances[provider_id] = provider
                else:
                    self._retired.add(provider)
            self._take_lease(provider)
        if close_loser is not None:
            try:
                await self._close_quietly(close_loser, f"the race-loser for {provider_id!r}")
            except BaseException:
                # Cancelled while closing the loser: the caller never receives ``provider``, so its lease is returned here.
                if self._drop_lease(provider):
                    self._spawn_close(provider)
                raise
        return provider

    async def release_provider(self, store: "ObjectStore") -> None:
        """Return a lease from :meth:`get_provider`. A retired store closes on its last release; a close failure is
        logged.
        """
        if self._drop_lease(store):
            await self._close_quietly(store, "a retired store")

    def _take_lease(self, store: "ObjectStore") -> None:
        self._leases[store] = self._leases.get(store, 0) + 1

    def _drop_lease(self, store: "ObjectStore") -> bool:
        """Return one lease; True when that was the last lease on a retired store, which the caller must now close. No await point, so no
        coroutine sees a half-updated count."""
        count = self._leases.get(store, 0)
        if count <= 0:
            return False
        if count > 1:
            self._leases[store] = count - 1
            return False
        del self._leases[store]
        if store in self._retired:
            self._retired.discard(store)
            return True
        return False

    def _retire(self, store: "ObjectStore") -> bool:
        """Take a store out of service: keep it open, retired, while leases are held; True when nothing holds one, so it must be closed now."""
        if self._leases.get(store, 0) > 0:
            self._retired.add(store)
            return False
        return True

    async def _close_quietly(self, store: "ObjectStore", what: str) -> None:
        try:
            await store.aclose()
        except Exception as exc:  # noqa: BLE001 - best effort: a close never fails the edit, the release or the shutdown that asked for it
            logger.warning("ObjectStoreRegistry: aclose() on %s failed: %s", what, exc)

    def _spawn_close(self, store: "ObjectStore") -> None:
        """Close an idle store from synchronous code (the flush hook), in a task that ``aclose`` waits for. With no running loop, retire it:
        ``aclose`` closes it."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._retired.add(store)
            return
        task = loop.create_task(self._close_quietly(store, "a flushed store"))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def get_default(self) -> RoutingObjectStore:
        """The routing store message attachments go through, built once: a put goes to the active provider, a get or
        delete to the recorded one.

        An id with no record is read from the database. Each call holds a lease for the whole call.
        """
        if self._routing is None:
            self._routing = self._build_routing(only_chosen=True)
        return self._routing

    async def get_files(self) -> RoutingObjectStore:
        """The routing store for files kept with a workspace: the active store, picked by an admin or not."""
        if self._files is None:
            self._files = self._build_routing(only_chosen=False)
        return self._files

    def _build_routing(self, *, only_chosen: bool) -> RoutingObjectStore:
        from primer.object_store.db import DbObjectStore
        from primer.model.artifact import ArtifactLocation
        from primer.model.providers.object_store import ActiveObjectStoreConfig

        return RoutingObjectStore(
            resolve=self.get_provider,
            release=self.release_provider,
            fallback=DbObjectStore(self._storage_provider),
            locations=self._storage_provider.get_storage(ArtifactLocation),
            active_config=self._storage_provider.get_storage(ActiveObjectStoreConfig),
            providers=self._storage,
            default_provider_id=self._default_provider_id,
            only_chosen=only_chosen,
        )

    async def invalidate(self, provider_id: str) -> None:
        """Drop one provider row's cached store in every process (only here when no bus is bound)."""
        if self._invalidation_bus is not None:
            await self._invalidation_bus.publish(InvalidationTopic.OBJECT_STORE_PROVIDER, provider_id)
        else:
            await self._invalidate_local(provider_id)

    async def _invalidate_local(self, provider_id: str) -> None:
        """Evict one provider's cached store: closed now when no call holds a lease on it, else retired and closed when the last lease returns."""
        async with self._lock:
            self._generation += 1
            inst = self._instances.pop(provider_id, None)
            close_now = inst is not None and self._retire(inst)
        if close_now:
            # Best effort: the row is already written, a failed close must not fail the edit.
            await self._close_quietly(inst, f"the dropped instance for {provider_id!r}")

    def _flush_local(self) -> None:
        """Drop every cached store, on a bus reconnect: idle ones are closed, leased ones retired.

        No lock, as it is synchronous with no await; bumping ``_generation`` stops a suspended ``get_provider``
        re-caching.
        """
        self._generation += 1
        dropped = list(self._instances.values())
        self._instances.clear()
        for inst in dropped:
            if self._retire(inst):
                self._spawn_close(inst)

    async def bind_invalidation_bus(self, bus: "InvalidationBus") -> None:
        """Wire the cache eviction to the bus, so an edit made in any process reaches this one. Idempotent."""
        if self._invalidation_bus is not None:
            return
        self._invalidation_bus = bus

        async def _on_event(provider_id: str) -> None:
            await self._invalidate_local(provider_id)

        try:
            subscription = await bus.subscribe(
                InvalidationTopic.OBJECT_STORE_PROVIDER, _on_event, on_reconnect=self._flush_local,
            )
        except BaseException:
            # Never leave the registry publishing to a bus it is not listening to: an unbound registry evicts locally.
            self._invalidation_bus = None
            raise
        self._invalidation_subs.append(subscription)

    async def aclose(self) -> None:
        """Unsubscribe, then close every store this registry holds, cached or retired (leased or not: this is the shutdown), and wait for the
        closes a flush started."""
        for sub in self._invalidation_subs:
            try:
                await sub.aclose()
            except Exception:  # noqa: BLE001 - best-effort
                pass
        self._invalidation_subs.clear()
        # The subscription is gone, so a later ``invalidate`` has to evict here instead of publishing to no one.
        self._invalidation_bus = None
        async with self._lock:
            self._generation += 1
            instances = list(self._instances.values()) + list(self._retired)
            self._instances.clear()
            self._retired.clear()
            self._leases.clear()
            closing = list(self._closing)
        for inst in instances:
            await self._close_quietly(inst, "an instance at shutdown")
        if closing:
            await asyncio.gather(*closing, return_exceptions=True)


def _default_factory(row, storage_provider):  # pragma: no cover - thin shim
    from primer.object_store.factory import build_object_store

    return build_object_store(row, storage_provider=storage_provider)


__all__ = ["ObjectStoreRegistry", "DEFAULT_OBJECT_STORE_ID"]
