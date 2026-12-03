"""Secret provider configuration.

Defines the top-level :class:`SecretProviderConfig` and its two backend
configs. The ``env`` backend resolves a secret named ``foo`` to an
environment variable under the configured prefix; the ``store`` backend
resolves it from the ``Secret`` table first, then the process env.
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field, model_validator


class SecretProviderType(str, Enum):
    """Supported Secret provider backends."""

    ENV = "env"
    STORE = "store"


class EnvSecretConfig(BaseModel):
    """Settings for the env-backed Secret provider.

    A secret named ``foo`` resolves to the environment variable
    ``<prefix><FOO>`` (name upper-cased). With the default prefix,
    ``foo`` -> ``PRIMER_SECRET_FOO``.
    """

    prefix: str = Field(
        default="PRIMER_SECRET_",
        description=(
            "Environment-variable prefix. The secret name is "
            "upper-cased and appended to this prefix."
        ),
    )


class StoreSecretConfig(BaseModel):
    """Settings for the store-backed Secret provider.

    The provider resolves a name from the ``Secret`` table first (the
    sealed value opened with the app's SecretBox, under the row's access
    rule), then the process env with the default ``PRIMER_SECRET_``
    prefix. It takes no settings.
    """


class SecretProviderConfig(BaseModel):
    """Top-level Secret provider configuration -- discriminated by ``provider``."""

    provider: SecretProviderType = Field(
        default=SecretProviderType.ENV,
        description="Which Secret backend to use.",
    )
    config: EnvSecretConfig | StoreSecretConfig = Field(
        default_factory=EnvSecretConfig,
        description="Backend-specific settings; must match ``provider``.",
    )

    @model_validator(mode="before")
    @classmethod
    def _default_store_config(cls, data: object) -> object:
        if (
            isinstance(data, dict)
            and data.get("provider") in (SecretProviderType.STORE, "store")
            and not data.get("config")
        ):
            data = {**data, "config": StoreSecretConfig()}
        return data

    @model_validator(mode="after")
    def _validate_config_matches(self) -> "SecretProviderConfig":
        if self.provider == SecretProviderType.ENV and not isinstance(
            self.config, EnvSecretConfig
        ):
            raise ValueError("provider='env' requires an EnvSecretConfig in 'config'")
        if self.provider == SecretProviderType.STORE and not isinstance(
            self.config, StoreSecretConfig
        ):
            raise ValueError(
                "provider='store' requires a StoreSecretConfig in 'config'"
            )
        return self
