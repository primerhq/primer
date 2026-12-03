"""Collection and Document data models.

A *collection* is a set of documents searchable by similarity, semantic,
or hybrid search. The collection declares which embedding provider and
model are used to vectorise its documents; documents reference their
collection by id and carry free-form metadata.

These types are configuration shapes only -- no storage backend, no
search semantics, and no vectorisation pipeline ship in this module.
Those concerns are handled by separate adapters (added in later
sub-projects) that read these models and turn them into operations
against a vector index.
"""

from __future__ import annotations

import re as _re
from datetime import datetime, timezone
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from primer.model.access import Owned
from primer.model.common import Describeable, Identifiable
from primer.model.search import CollectionCrossEncoder


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_SLUG_RE = _re.compile(r"[a-z0-9._-]+")


class CollectionEmbedder(BaseModel):
    """Which embedding provider + model a collection uses to vectorise documents.

    The ``provider_id`` references an :class:`primer.model.provider.EmbeddingProvider`
    by its user-chosen id; the ``model`` names one of that provider's
    permitted embedding models. Both are validated against the application's
    configured providers at runtime, not here -- this model just carries
    the reference.
    """

    provider_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Identifier of the EmbeddingProvider configured for this "
            "collection. Must match an EmbeddingProvider.id in the "
            "application's provider registry."
        ),
    )
    model: str = Field(
        ...,
        min_length=1,
        description=(
            "Provider-side embedding model name to use for this "
            "collection (e.g. 'text-embedding-3-small'). Must be one "
            "of the models permitted on the referenced provider."
        ),
    )


class ChunkingConfig(BaseModel):
    """Chunk sizing for the markdown heading-aware splitter (section 6)."""

    max_chars: int = Field(
        default=1500, ge=200, le=20000,
        description="Target maximum characters per chunk.",
    )
    overlap: int = Field(
        default=200, ge=0, le=2000,
        description="Tail characters carried over between adjacent chunks.",
    )


class CollectionSearchConfig(BaseModel):
    """Per-collection semantic-search opt-in block. None on the parent
    Collection means grep-only (the default)."""

    embedder: CollectionEmbedder = Field(
        ..., description="Embedding provider + model for this collection.",
    )
    vector_store_provider_id: str = Field(
        ..., min_length=1,
        description="Id of the SemanticSearchProvider holding the vectors.",
    )
    cross_encoder: CollectionCrossEncoder | None = Field(
        default=None,
        description="Optional cross-encoder rerank provider + model.",
    )
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    state: Literal["ready", "indexing", "error"] = Field(default="indexing")
    error: str | None = Field(
        default=None, description="Human-readable hint when state == 'error'.",
    )


class CollectionSourceState(BaseModel):
    """Sync state of a git-backed collection's source. Platform-managed: a client may read it, never set it."""

    last_commit: str | None = Field(
        default=None,
        description="HEAD of the last successful sync.",
    )
    last_synced_at: datetime | None = Field(
        default=None,
        description="When the last successful sync ran.",
    )
    status: Literal["idle", "syncing", "error"] = Field(
        default="idle",
        description="idle = no sync running; syncing = one in flight; error = the last sync failed.",
    )
    error: str | None = Field(
        default=None,
        description="Message of the last failed sync; cleared by a successful one.",
    )
    pending_changes: int = Field(
        default=0, ge=0,
        description="Local edits not yet pushed (writable collections).",
    )


class CollectionSource(BaseModel):
    """Where a collection's documents come from: a git repository (spec 3.1).

    Set at creation; the kind cannot change later. ``state`` is
    platform-managed (the sync engine writes it).
    """

    kind: Literal["git"] = Field(description="Source kind; only git in this release.")
    url: str = Field(
        ..., min_length=1,
        description="HTTPS or SSH remote (or a local path).",
    )
    branch: str | None = Field(
        default=None,
        description="Branch to follow; None = the remote's default branch (pinned at first clone).",
    )
    subdir: str | None = Field(
        default=None,
        description="Only files below this path become documents; document paths are relative to it.",
    )
    include: list[str] = Field(
        default_factory=lambda: ["**/*.md"],
        description="Glob patterns of files to import; ** crosses /, * and ? do not.",
    )
    secret_id: str | None = Field(
        default=None,
        description="Secret used as an HTTPS token or an SSH private key; None = the server's own git configuration.",
    )
    refresh_minutes: int | None = Field(
        default=None, ge=5,
        description="Automatic sync period; None = manual only.",
    )
    writable: bool = Field(
        default=False,
        description="Whether local document edits and push-back are allowed.",
    )
    push_mode: Literal["direct", "pull_request"] | None = Field(
        default=None,
        description="How a push lands: a commit to the branch, or a pull request against it. Required when writable.",
    )
    state: CollectionSourceState = Field(
        default_factory=CollectionSourceState,
        description="Read-only sync state, written by the sync engine.",
    )

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        v = v.strip()
        if not v or any(c.isspace() for c in v):
            raise ValueError("url must be a single non-blank token without spaces")
        return v

    @field_validator("subdir")
    @classmethod
    def _check_subdir(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip("/")
        if not v:
            raise ValueError("subdir must be a non-empty path")
        if ".." in v.split("/"):
            raise ValueError("subdir must not contain .. segments")
        return v

    @model_validator(mode="after")
    def _push_mode_required_when_writable(self) -> "CollectionSource":
        if self.writable and self.push_mode is None:
            raise ValueError("push_mode is required when writable is true")
        return self


class Collection(Owned, Describeable):
    """A wiki of pure-text documents; optionally vectorised via `search`.

    Owned (access-control spec 6.2): read = read and search its documents, full = write them, owner = delete, share,
    enable or disable search. Its documents carry no access of their own; they inherit the collection's.
    """

    _id_prefix: ClassVar[str] = "collection"

    search: CollectionSearchConfig | None = Field(
        default=None,
        description="Semantic-search opt-in. None = grep-only.",
    )
    system: bool = Field(
        default=False,
        description="System-owned: its documents cannot be written and the collection cannot be deleted through any user path, but its description and search config can still be edited. Set by the platform only: a create that sets it and an update that changes it are refused.",
    )
    source: CollectionSource | None = Field(
        default=None,
        description=(
            "When set, the documents mirror this git repository: a sync maps the repo tree onto the "
            "document tree (spec 3.1). Set at creation; the kind cannot change later. A collection "
            "without a source behaves exactly as before."
        ),
    )
    next_fire_at: datetime | None = Field(
        default=None,
        description=(
            "Next scheduled sync of the git source (spec 3.2). Platform-managed by the "
            "COLLECTION_SYNC claim lease the trigger pattern arms on creation and re-arms on "
            "each release; None = nothing scheduled. Never client-set."
        ),
    )


class Document(Identifiable):
    """A single document stored in a :class:`Collection`.

    Inherits ``id`` from :class:`Identifiable`. ``collection_id`` is the
    id of the owning :class:`Collection`. Documents form a tree inside
    that collection: ``parent_id`` names the parent (None at the root),
    ``slug`` is this node's path segment, and ``path`` is the derived
    slug chain the tree service maintains. ``title`` is a display label
    that falls back to the slug, and ``meta`` is a free-form bag the
    application can use for filtering, routing, or display.

    The document's body is not on this model. It lives in the content
    store keyed by the document id, which is its single location -- a
    document with no content row genuinely has no body, rather than
    having one stashed somewhere backend-specific.
    """

    _id_prefix: ClassVar[str] = "document"

    collection_id: str = Field(..., min_length=1)
    parent_id: str | None = Field(
        default=None, description="Parent document id; None = collection root.",
    )
    slug: str = Field(
        ..., min_length=1,
        description="Path segment under the parent. Strict charset [a-z0-9-] "
        "is enforced at the API/tree-service edge; the model accepts "
        "[a-z0-9._-] for transitional rows.",
    )
    title: str | None = Field(
        default=None, description="Display title; defaults to the slug when unset.",
    )
    path: str = Field(
        ..., min_length=1,
        description="Derived slug-chain mirror maintained by the tree service.",
    )
    meta: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, v: str) -> str:
        if not _SLUG_RE.fullmatch(v):
            raise ValueError("slug must match [a-z0-9._-]+")
        return v

    @field_validator("path")
    @classmethod
    def _validate_path(cls, v: str) -> str:
        if v.startswith("/") or v.endswith("/"):
            raise ValueError("path must not start or end with '/'")
        if "\\" in v:
            raise ValueError("path must not contain a backslash")
        if any(ord(ch) < 0x20 for ch in v):
            raise ValueError("path must not contain ASCII control characters")
        for seg in v.split("/"):
            if seg in ("", ".", ".."):
                raise ValueError("path must not contain empty, '.', or '..' segments")
            if seg != seg.strip() or seg.strip() == "":
                raise ValueError(
                    "path segments must not be empty or have leading/trailing "
                    "whitespace"
                )
        return v
