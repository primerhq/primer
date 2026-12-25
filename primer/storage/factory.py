"""Factory that dispatches a :class:`StorageProviderConfig` to a concrete provider."""

from __future__ import annotations

from primer.int.storage_provider import StorageProvider
from primer.model.except_ import ConfigError
from primer.model.provider import StorageProviderConfig, StorageProviderType


class StorageProviderFactory:
    """Build a :class:`StorageProvider` from a config: Postgres, or embedded SQLite (only with the ``in_memory``
    scheduler, in one process).
    """

    @staticmethod
    def create(config: StorageProviderConfig) -> StorageProvider:
        """Return an un-initialised provider; the caller runs ``initialize()`` and ``aclose()``."""
        if config.provider == StorageProviderType.POSTGRES:
            from primer.storage.postgres import PostgresStorageProvider

            return PostgresStorageProvider(config.config)  # type: ignore[arg-type]
        if config.provider == StorageProviderType.SQLITE:
            from primer.storage.sqlite import SqliteStorageProvider

            return SqliteStorageProvider(config.config)  # type: ignore[arg-type]
        raise ConfigError(f"unknown StorageProviderType {config.provider!r}")
