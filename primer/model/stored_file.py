"""Files kept with a workspace in the object store, and who holds each stored object."""

from __future__ import annotations

import hashlib
from datetime import datetime
from urllib.parse import quote

from pydantic import BaseModel, Field

from primer.model.common import Identifiable

#: The longest path: what S3 takes for a key. A row also repeats every parent folder of its path, so it cannot be endless.
MAX_PATH_LENGTH = 1024


def stored_file_id(workspace_id: str, path: str) -> str:
    """The id of the row of one file: ``sf-`` plus the first 32 hex digits of the sha256 of the workspace id and the path."""
    digest = hashlib.sha256(f"{workspace_id}\0{path}".encode()).hexdigest()
    return f"sf-{digest[:32]}"


def folders_of(path: str) -> list[str]:
    """Every folder a path is in, outermost first: ``a/b/c.txt`` gives ``[a, a/b]``, ``c.txt`` an empty list."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def file_link(workspace_id: str, path: str) -> str:
    """The link to a file on this server. Who opens it must be signed in and may read the workspace."""
    return "/".join(["/files", quote(workspace_id, safe=""), *(quote(part, safe="") for part in path.split("/"))])


class StoredFile(Identifiable):
    """One file kept with a workspace. One row per path, kept so by :func:`stored_file_id`."""

    workspace_id: str = Field(
        ...,
        min_length=1,
        description="The workspace the file is kept with.",
    )
    path: str = Field(
        ...,
        min_length=1,
        max_length=MAX_PATH_LENGTH,
        description="The path of the file within the workspace.",
    )
    folder: str = Field(
        default="",
        description="The folder the file is in; the empty string at the top of the workspace.",
    )
    folders: list[str] = Field(
        default_factory=list,
        description="Every folder the file is in, outermost first.",
    )
    object_id: str = Field(
        ...,
        min_length=1,
        description="The id of the object in the object store that holds the file's bytes.",
    )
    size: int = Field(
        ...,
        ge=0,
        description="The size of the file in bytes.",
    )
    mime_type: str = Field(
        ...,
        min_length=1,
        description="The MIME type of the file.",
    )
    sha256: str = Field(
        ...,
        min_length=1,
        description="The sha256 digest of the file's bytes.",
    )
    created_by: str | None = Field(
        default=None,
        description="The person who created the file, when known.",
    )
    created_at: datetime = Field(
        ...,
        description="When the file was created.",
    )
    updated_by: str | None = Field(
        default=None,
        description="The person who last changed the file, when known.",
    )
    updated_at: datetime = Field(
        ...,
        description="When the file was last changed.",
    )


class StoredFileInfo(BaseModel):
    """A stored file as the API and the tools show it."""

    path: str = Field(..., description="The path of the file within the workspace's stored files.")
    size: int = Field(..., description="The size of the file in bytes.")
    mime_type: str = Field(..., description="The media type of the file.")
    sha256: str = Field(..., description="The sha256 digest of the file's bytes, in hex.")
    created_by: str | None = Field(default=None, description="Id of the user who created the file, when known.")
    created_at: datetime = Field(..., description="When the file was created.")
    updated_by: str | None = Field(default=None, description="Id of the user who last changed the file, when known.")
    updated_at: datetime = Field(..., description="When the file was last changed.")
    link: str = Field(..., description="Path of the file's link on this server. It opens for anyone who is signed in and may read the workspace.")

    @classmethod
    def of(cls, row: StoredFile) -> StoredFileInfo:
        return cls(**{name: getattr(row, name) for name in cls.model_fields if name != "link"}, link=file_link(row.workspace_id, row.path))


class StoredObject(Identifiable):
    """Who needs the bytes of one stored object. Message attachments have no such row and are never removed by the sweep.

    The id is the object's own id in the object store.
    """

    holders: list[str] = Field(
        default_factory=list,
        description="Who needs the bytes; ``file:<workspace id>`` for a stored file.",
    )
    idle_since: datetime | None = Field(
        default=None,
        description="Since when nobody holds the object; ``None`` while someone does.",
    )
    removing: bool = Field(
        default=False,
        description="The object's bytes are being removed; nobody can hold it any more.",
    )


__all__ = ["MAX_PATH_LENGTH", "StoredFile", "StoredFileInfo", "StoredObject", "file_link", "folders_of", "stored_file_id"]
