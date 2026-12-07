"""Artifact-storage provider configuration (chat media bytes).

Defines the operator-managed :class:`ArtifactStorageProvider` entity and
the discriminated set of backend configs (DB / filesystem / S3) it can
carry, and :class:`ActiveArtifactStorageConfig`, the singleton that names
the provider NEW artifacts are written to.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from primer.model.common import Identifiable, ReferenceAwareSecret
from primer.model.masked_url import NonAdminStrippedUrlStr

#: Reserved id of the auto-seeded default provider (the DB backend), so chat media works with zero operator configuration. It is the store
#: new artifacts go to until another is selected, and the store that holds every artifact with no location record. It is defined here, in a
#: leaf module, because ``primer.artifact`` must not import ``primer.api`` (``primer/artifact/checks.py`` reads it, ``primer.toolset.system``
#: imports that check, and ``primer.api`` imports ``primer.toolset.system``). ``primer.artifact.factory`` and
#: ``primer.api.registries.artifact_storage_registry`` re-export the same object.
DEFAULT_ARTIFACT_PROVIDER_ID: str = "artifact-storage-default"

#: Id of the singleton :class:`ActiveArtifactStorageConfig` row.
ACTIVE_ARTIFACT_STORAGE_CONFIG_ID: str = "_active_artifact_storage_config"

#: Why a row with exactly one of the two S3 keys is refused (``S3ArtifactConfig.missing_key``): ``primer/artifact/checks.py`` refuses the write
#: with it and ``primer/artifact/s3.py`` refuses to build a store from such a row.
S3_KEYS_INCOMPLETE_MESSAGE = "set both access_key and secret_key, or neither to use the server's own credentials"

#: How an S3 request names its bucket: ``path`` puts it in the URL path, ``virtual`` in the host name, and ``auto`` lets primer choose
#: (``path`` when ``endpoint_url`` is set, which is what MinIO and most S3-compatible servers need, and botocore's own default on AWS).
S3AddressingStyle = Literal["auto", "path", "virtual"]


class ArtifactStorageProviderType(str, Enum):
    """Supported artifact-storage backends for chat media bytes."""

    DB = "db"
    FILESYSTEM = "filesystem"
    S3 = "s3"


class DbArtifactConfig(BaseModel):
    """Config for the DB-backed artifact store (no fields).

    Bytes are persisted as ``Artifact`` rows through the platform
    StorageProvider; there is nothing backend-specific to configure.
    """

    model_config = ConfigDict(extra="forbid")


class FilesystemArtifactConfig(BaseModel):
    """Config for a filesystem-backed artifact store (``primer.artifact.filesystem``): the artifact files live in one folder that every server
    process reads and writes."""

    model_config = ConfigDict(extra="forbid")

    root: str = Field(
        ...,
        description=(
            "Absolute path of the folder the artifact files are written under. It must be on a volume shared by every API and worker process, "
            "mounted at this same path in each of them."
        ),
    )


class S3ArtifactConfig(BaseModel):
    """Config for an S3 / S3-compatible artifact store.

    The four optional connection fields (``endpoint_url``, ``region``, ``access_key``, ``secret_key``) read a blank string as unset. The console
    sends ``""`` for an empty box (board ticket T3), and a ``""`` endpoint would otherwise reach botocore as an empty URL and, being another
    "origin" than the stored ``None``, make an edit refuse the served key masks. With no keys the store uses the ambient AWS credentials.
    """

    model_config = ConfigDict(extra="forbid")

    #: The values that say where the objects are: ONE definition, read by ``S3ArtifactStorage.serves`` and by the pre-write update check
    #: (``primer.artifact.checks``). New keys or another addressing style reach the same objects and are not part of it.
    LOCATION_FIELDS: ClassVar[tuple[str, ...]] = ("bucket", "prefix", "endpoint_url", "region")
    #: The location fields an edit may change when the new settings still reach the stored objects (a renamed host, a corrected region): the update
    #: check verifies it by reading one held artifact. The others (bucket, prefix) name the objects themselves and are refused while any are held.
    VERIFIABLE_FIELDS: ClassVar[tuple[str, ...]] = ("endpoint_url", "region")

    bucket: str = Field(..., description="Target bucket name.")
    prefix: str = Field(default="", description="Key prefix for stored objects.")
    endpoint_url: NonAdminStrippedUrlStr | None = Field(
        default=None, description="Override endpoint (S3-compatible stores).",
    )
    region: str | None = Field(default=None, description="Bucket region.")
    addressing_style: S3AddressingStyle = Field(
        default="auto",
        description=(
            "How requests name the bucket: 'path', 'virtual' (virtual-hosted), or 'auto' (path-style when an "
            "endpoint URL is set, else botocore's own choice)."
        ),
    )
    access_key: ReferenceAwareSecret | None = Field(
        default=None, description="Access key id.",
    )
    secret_key: ReferenceAwareSecret | None = Field(
        default=None, description="Secret access key.",
    )

    @field_validator("endpoint_url", "region", "access_key", "secret_key", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        """A string that is empty once stripped is the unset value. ``prefix`` is not in the list: its empty string is a real value."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    def location(self) -> tuple[Any, ...]:
        """The values of :attr:`LOCATION_FIELDS`, in order."""
        return tuple(getattr(self, name) for name in self.LOCATION_FIELDS)

    def missing_key(self) -> Literal["access_key", "secret_key"] | None:
        """The key a half pair lacks: ``secret_key`` when only the access key is set, ``access_key`` when only the secret key is, ``None`` for
        both or neither.

        A half pair is refused, never completed from the server's ambient credentials (a pod role, an env pair): botocore would sign with an
        identity the operator did not name. It is a check the writes and the S3 store run, not a validator, so a row stored before the rule
        still loads (and is refused when it is built).
        """
        has_access, has_secret = _is_set(self.access_key), _is_set(self.secret_key)
        if has_access == has_secret:
            return None
        return "secret_key" if has_access else "access_key"


def _is_set(key: SecretStr | None) -> bool:
    return key is not None and bool(key.get_secret_value().strip())


class ArtifactStorageProvider(Identifiable):
    """Operator-managed artifact-storage backend for chat media bytes.

    Stored as a CRUD-able row alongside the other providers. The
    discriminated ``config`` carries backend-specific settings; the
    ``provider`` discriminator chooses which config shape is valid. The
    default ``DB`` backend needs no config.
    """

    _id_prefix: ClassVar[str] = "artifact-storage-provider"

    provider: ArtifactStorageProviderType = Field(
        ...,
        description="Which artifact-storage backend to use.",
    )
    config: DbArtifactConfig | FilesystemArtifactConfig | S3ArtifactConfig = Field(
        default_factory=DbArtifactConfig,
        description="Backend-specific settings; must match ``provider``.",
    )
    secret_referrer: str | None = Field(
        default=None,
        description=(
            "The user id of the person who last wrote a ${secret:NAME} reference into this row (spec 5.3). "
            "Server-set by the write hook when a new or changed reference is written (a request body cannot "
            "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
            "every build; None on rows written before this change: they resolve as nobody."
        ),
    )

    @model_validator(mode="after")
    def _validate_config_matches(self) -> "ArtifactStorageProvider":
        expected = {
            ArtifactStorageProviderType.DB: DbArtifactConfig,
            ArtifactStorageProviderType.FILESYSTEM: FilesystemArtifactConfig,
            ArtifactStorageProviderType.S3: S3ArtifactConfig,
        }[self.provider]
        if not isinstance(self.config, expected):
            raise ValueError(
                f"provider={self.provider.value!r} requires a "
                f"{expected.__name__} in 'config'"
            )
        return self


class ActiveArtifactStorageConfig(Identifiable):
    """Singleton row at id :data:`ACTIVE_ARTIFACT_STORAGE_CONFIG_ID`: the provider NEW artifacts are written to.

    Read on every write and never cached, so a switch is seen by every process at once. Artifacts already written stay on the provider that
    holds them (see :class:`primer.model.artifact.ArtifactLocation`). The row is absent until an operator selects a store, which reads as the
    reserved default (:data:`DEFAULT_ARTIFACT_PROVIDER_ID`, the database). It has no id prefix: the row is always addressed by its one id.
    """

    provider_id: str = Field(
        default=DEFAULT_ARTIFACT_PROVIDER_ID,
        min_length=1,
        description="Id of the ArtifactStorageProvider row that new artifacts are written to.",
    )
