"""One adapter per row, built on first use and retired when the row changes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from primer.api.registries._invalidation import BusInvalidated
from primer.api.registries.retirement import AdapterRetirement
from primer.model.except_ import NotFoundError
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity

if TYPE_CHECKING:
    from primer.int.coordinator import InvalidationTopic
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider

AdapterT = TypeVar("AdapterT")


class PerRowRegistry(BusInvalidated, Generic[AdapterT]):
    """Cache and lifecycle of one adapter per row; a subclass names its topic, label and factory."""

    _logger: logging.Logger  # the subclass's module logger, so each registry logs under its own name

    def __init__(
        self,
        *,
        topic: "InvalidationTopic | None",
        label: str,
        storage: "Storage[Any]",
        factory: Callable[[Any], AdapterT],
        retire_idle_seconds: float,
        secret_provider: "SecretProvider | None" = None,
        storage_provider: "StorageProvider | None" = None,
    ) -> None:
        self._retirement = AdapterRetirement(retire_idle_seconds)
        self._init_invalidation(topic)
        self._label = label
        self._storage = storage
        self._factory = factory
        self._secret_provider = secret_provider
        # For the referrer's live user row; None on an unwired install.
        self._storage_provider = storage_provider
        self._instances: dict[str, AdapterT] = {}
        self._lock = asyncio.Lock()
        # Bumped by every eviction and flush: a get that read its row before one never caches what it built.
        self._generation = 0

    async def _get(self, key: str) -> AdapterT:
        """The row's live adapter, cached per id; built outside the lock, and the loser of a same-id race is closed."""
        async with self._lock:
            cached = self._instances.get(key)
            if cached is not None:
                return cached

        generation = self._generation
        row = await self._storage.get(key)
        site = f"{self._label} provider {key!r}"
        if row is None:
            raise NotFoundError(f"{site} does not exist")
        # A ``${secret:NAME}`` is resolved here: the build is the one moment the value is known.
        row = await resolve_row(
            row, self._secret_provider,
            identity=await referrer_identity(row, self._storage_provider, site=site),
            site=site,
        )
        candidate = await self._build(row)

        async with self._lock:
            winner = self._instances.get(key)
            if winner is None:
                if self._generation == generation:
                    self._instances[key] = candidate
                else:
                    # Built from a row read before an eviction: for this caller only.
                    self._retirement.retire(candidate, self._retire_label(key))
                return candidate

        try:
            await candidate.aclose()
        except Exception as exc:  # noqa: BLE001 - non-fatal
            self._warn_loser_close(key, candidate, exc)
        return winner

    async def _build(self, row: Any) -> AdapterT:
        """A new adapter for ``row``, its calls counted so that retiring it waits for them."""
        return self._retirement.track(self._factory(row))

    def _retire_label(self, key: str) -> str:
        """What the retirement's log lines call the adapter, beside its class."""
        return ""

    def _log_name(self) -> str:
        return type(self).__name__

    def _warn_loser_close(self, key: str, candidate: AdapterT, exc: Exception) -> None:
        self._logger.warning("%s: race-loser aclose failed: %s", self._log_name(), exc)

    async def _invalidate_local(self, key: str) -> None:
        """Drop one row's adapter in this process and retire it."""
        async with self._lock:
            self._generation += 1
            instance = self._instances.pop(key, None)
        if instance is not None:
            self._retirement.retire(instance, self._retire_label(key))  # closed once its in-flight calls are done

    def _flush_local(self) -> None:
        """A bus reconnect may have dropped evictions: retire every cached adapter, so the next get rebuilds."""
        self._generation += 1
        instances, self._instances = list(self._instances.values()), {}
        for instance in instances:
            self._retirement.retire(instance)

    async def aclose(self) -> None:
        """Unsubscribe, then drop and close every cached and retired adapter."""
        await self._unbind_invalidation_bus()
        async with self._lock:
            instances = list(self._instances.values())
            self._instances.clear()
        for instance in instances:
            try:
                await instance.aclose()
            except Exception as exc:  # noqa: BLE001 - best effort
                self._logger.warning("%s.aclose: instance close failed: %s", self._log_name(), exc)
        await self._retirement.close_all()
