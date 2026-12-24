"""Chat media bytes, referenced by ``artifact_id``.

Only the DB backend stores an ``Artifact``; ``ArtifactLocation`` records which provider holds bytes elsewhere, so they
are found after the active store changes.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import BeforeValidator, Field, PlainSerializer

from primer.model.chat import _decode_b64_if_str, _encode_b64_for_json
from primer.model.common import Identifiable


class Artifact(Identifiable):
    """One stored binary blob of chat media."""

    _id_prefix: ClassVar[str] = "artifact"

    mime_type: str = Field(
        ...,
        description="MIME type of the bytes (e.g. 'image/png', 'application/pdf').",
    )
    filename: str | None = Field(
        default=None,
        description="Original filename, when the source provided one.",
    )
    size: int = Field(
        ...,
        description="Size of ``data`` in bytes (after any compression).",
    )
    data: Annotated[
        bytes,
        BeforeValidator(_decode_b64_if_str),
        PlainSerializer(_encode_b64_for_json, return_type=str, when_used="json"),
    ] = Field(
        ...,
        description="Raw artifact bytes. Pydantic accepts base64-encoded strings.",
    )


class ArtifactLocation(Identifiable):
    """Which artifact-storage provider holds the bytes of one artifact.

    The row id IS the artifact id, so there is exactly one record per artifact and a lookup is a primary-key read. It is written only for
    backends whose ids the database cannot serve (filesystem, S3; ``ArtifactStorage.needs_location_record``). An artifact id with no record
    is read from the database. There is no id prefix: the id is the artifact's, never minted here.
    """

    provider_id: str = Field(
        ...,
        min_length=1,
        description="Id of the ArtifactStorageProvider row that holds this artifact's bytes.",
    )


__all__ = ["Artifact", "ArtifactLocation"]
