"""Secret provider configuration: ``store`` (the default: the ``Secret`` table, then the process env) or ``env`` (a
prefixed environment variable).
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
        default=SecretProviderType.STORE,
        description=(
            "Which Secret backend to use. The store backend is the default: "
            "it reads the Secret table first, so a secret created on the "
            "Secrets page or through system__create_secret resolves with no "
            "config (and the process env still resolves through its "
            "PRIMER_SECRET_ fallback)."
        ),
    )
    config: EnvSecretConfig | StoreSecretConfig = Field(
        default_factory=StoreSecretConfig,
        description=(
            "Backend-specific settings; must match ``provider``. Unset, it "
            "gets the backend's own default."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _default_backend_config(cls, data: object) -> object:
        """Decide each provider's default config here; an explicit one is kept, a mismatch is refused by the after
        validator.
        """
        if not isinstance(data, dict) or data.get("config"):
            return data
        provider = data.get("provider", SecretProviderType.STORE)
        default = (
            EnvSecretConfig()
            if provider in (SecretProviderType.ENV, "env")
            else StoreSecretConfig()
        )
        return {**data, "config": default}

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
