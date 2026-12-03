"""Factory that dispatches a :class:`SecretProviderConfig` to a concrete provider."""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.int.secret_provider import SecretProvider
from primer.model.except_ import ConfigError
from primer.model.provider import SecretProviderConfig, SecretProviderType

if TYPE_CHECKING:
    from primer.common.secret_box import SecretBox
    from primer.int.storage_provider import StorageProvider


class SecretProviderFactory:
    """Construct a :class:`SecretProvider` from a discriminated config."""

    @staticmethod
    def create(
        config: SecretProviderConfig,
        *,
        storage_provider: "StorageProvider | None" = None,
        secret_box: "SecretBox | None" = None,
    ) -> SecretProvider:
        """Return an un-initialised provider matching ``config.provider``.

        The ``store`` backend also needs the ``storage_provider`` (the
        ``Secret`` table) and the ``secret_box`` (it opens the sealed
        values); the ``env`` backend ignores both. Caller is responsible
        for ``await provider.initialize()`` before use and
        ``await provider.aclose()`` at shutdown.
        """
        if config.provider == SecretProviderType.ENV:
            from primer.secret.env import EnvSecretProvider

            return EnvSecretProvider(prefix=config.config.prefix)
        if config.provider == SecretProviderType.STORE:
            from primer.secret.store import StoreSecretProvider

            if storage_provider is None or secret_box is None:
                raise ConfigError(
                    "the store secret backend needs the storage provider and the secret box"
                )
            return StoreSecretProvider(storage_provider, secret_box)
        raise ConfigError(f"unknown SecretProviderType {config.provider!r}")
