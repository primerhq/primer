"""Object-store provider config (chat media): DB, filesystem or S3, and the singleton naming where new artifacts
go.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from primer.model.common import Identifiable, ReferenceAwareSecret
from primer.model.masked_url import NonAdminStrippedUrlStr

#: The seeded DB provider: new artifacts go here until another is selected, and it holds those with no location record.
#: Defined here because ``primer.object_store`` must not import ``primer.api``.
DEFAULT_OBJECT_STORE_ID: str = "artifact-storage-default"

#: Id of the singleton :class:`ActiveObjectStoreConfig` row.
ACTIVE_OBJECT_STORE_CONFIG_ID: str = "_active_object_store_config"

#: The folder store a new install gets. It alone starts again with an empty folder when its folder is gone.
LOCAL_OBJECT_STORE_ID: str = "object-store-local"

#: Refusal text for a row with only one of the two S3 keys.
S3_KEYS_INCOMPLETE_MESSAGE = "set both access_key and secret_key, or neither to use the server's own credentials"

#: ``path`` puts the bucket in the URL path, ``virtual`` in the host name; ``auto`` is ``path`` when ``endpoint_url`` is
#: set.
S3AddressingStyle = Literal["auto", "path", "virtual"]


class ObjectStoreProviderType(str, Enum):
    """Supported object-store backends for chat media bytes."""

    DB = "db"
    FILESYSTEM = "filesystem"
    S3 = "s3"


class DbObjectStoreConfig(BaseModel):
    """Config for the DB-backed object store (no fields).

    Bytes are persisted as ``Artifact`` rows through the platform
    StorageProvider; there is nothing backend-specific to configure.
    """

    model_config = ConfigDict(extra="forbid")


class FilesystemObjectStoreConfig(BaseModel):
    """Config for a filesystem-backed object store (``primer.object_store.filesystem``): the artifact files live in one folder that every server
    process reads and writes."""

    model_config = ConfigDict(extra="forbid")

    root: str = Field(
        ...,
        description=(
            "Absolute path of the folder the artifact files are written under. It must be on a volume shared by every API and worker process, "
            "mounted at this same path in each of them."
        ),
    )


class S3ObjectStoreConfig(BaseModel):
    """Config for an S3 / S3-compatible object store.

    The four optional connection fields (``endpoint_url``, ``region``, ``access_key``, ``secret_key``) read a blank string as unset. The console
    sends ``""`` for an empty box, and a ``""`` endpoint would otherwise reach botocore as an empty URL and, being another
    "origin" than the stored ``None``, make an edit refuse the served key masks. With no keys the store uses the ambient AWS credentials.
    """

    model_config = ConfigDict(extra="forbid")

    #: The fields that say where the objects are, read by ``S3ObjectStore.serves`` and the pre-write update check.
    LOCATION_FIELDS: ClassVar[tuple[str, ...]] = ("bucket", "prefix", "endpoint_url", "region")
    #: Editable if the new settings still reach the held objects (checked by reading one); bucket and prefix are refused
    #: while any are held.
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
        """The key a half pair lacks, else ``None``; a half pair is refused, never completed from the server's ambient
        credentials.

        Run by the writes and the S3 store, not a validator, so a row stored before the rule still loads.
        """
        has_access, has_secret = _is_set(self.access_key), _is_set(self.secret_key)
        if has_access == has_secret:
            return None
        return "secret_key" if has_access else "access_key"


def _is_set(key: SecretStr | None) -> bool:
    return key is not None and bool(key.get_secret_value().strip())


class ObjectStoreProvider(Identifiable):
    """Operator-managed object-store backend for chat media bytes.

    Stored as a CRUD-able row alongside the other providers. The
    discriminated ``config`` carries backend-specific settings; the
    ``provider`` discriminator chooses which config shape is valid. The
    default ``DB`` backend needs no config.
    """

    _id_prefix: ClassVar[str] = "object-store-provider"

    provider: ObjectStoreProviderType = Field(
        ...,
        description="Which object-store backend to use.",
    )
    config: DbObjectStoreConfig | FilesystemObjectStoreConfig | S3ObjectStoreConfig = Field(
        default_factory=DbObjectStoreConfig,
        description="Backend-specific settings; must match ``provider``.",
    )
    secret_referrer: str | None = Field(
        default=None,
        description=(
            "The user id of the person who last wrote a ${secret:NAME} reference into this row. "
            "Server-set by the write hook when a new or changed reference is written (a request body cannot "
            "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
            "every build; None on rows written before this change: they resolve as nobody."
        ),
    )

    @model_validator(mode="after")
    def _validate_config_matches(self) -> "ObjectStoreProvider":
        expected = {
            ObjectStoreProviderType.DB: DbObjectStoreConfig,
            ObjectStoreProviderType.FILESYSTEM: FilesystemObjectStoreConfig,
            ObjectStoreProviderType.S3: S3ObjectStoreConfig,
        }[self.provider]
        if not isinstance(self.config, expected):
            raise ValueError(
                f"provider={self.provider.value!r} requires a "
                f"{expected.__name__} in 'config'"
            )
        return self


class ActiveObjectStoreConfig(Identifiable):
    """Singleton row at id :data:`ACTIVE_OBJECT_STORE_CONFIG_ID`: the provider NEW artifacts are written to.

    Read on every write and never cached, so a switch is seen by every process at once. Artifacts already written stay on the provider that
    holds them (see :class:`primer.model.artifact.ArtifactLocation`). While :attr:`chosen` is False no operator has picked a store yet and
    message attachments stay in the database (:data:`DEFAULT_OBJECT_STORE_ID`); any store an operator selects through ``set_active_object_store``
    makes the row chosen. It has no id prefix: the row is always addressed by its one id.
    """

    provider_id: str = Field(
        default=DEFAULT_OBJECT_STORE_ID,
        min_length=1,
        description="Id of the ObjectStoreProvider row that new artifacts are written to.",
    )
    chosen: bool = Field(
        default=True,
        description=(
            "False while the store is the one a new install starts with and no admin has picked one: message attachments then stay in the "
            "database. Picking any store makes it true."
        ),
    )
