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

import os
import re as _re
from datetime import datetime, timezone
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from primer.model.access import Owned
from primer.model.common import Describeable, Identifiable, reading_a_stored_row
from primer.model.search import CollectionCrossEncoder


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_SLUG_RE = _re.compile(r"[a-z0-9._-]+")

#: A git source may point at a local path or a ``file://`` url only when the operator opts in
#: (fix round 4): the default is remote forms alone, so a create cannot read any repository
#: the server process can reach. The sync engine reads the same flag for its protocol set.
_GIT_LOCAL_URLS_ENV = "PRIMER_GIT_ALLOW_LOCAL_URLS"


def git_local_urls_allowed() -> bool:
    """Whether a git source url may be a local path or a ``file://`` url (fix round 4)."""
    return os.getenv(_GIT_LOCAL_URLS_ENV) == "1"


def _refuse_dash_starting(parts: tuple[str, ...]) -> None:
    """A user, host or path beginning with a dash would reach ssh or git in option position
    (a host such as ``-oProxyCommand=x`` is the CVE-2017-1000117 pattern). Refused in every
    form: the validator must not rely on the installed git refusing it."""
    for part in parts:
        if part.startswith("-"):
            raise ValueError(
                "the user, host or path of the url must not start with -: "
                "it would reach ssh or git in option position"
            )


#: A ``<transport>::`` remote-helper form (``ext::sh -c ...``): git would hand the address
#: to a helper and ``ext`` runs it through a shell. Matched on the transport prefix, so an
#: IPv6 authority (``https://[::1]/x``) is not caught.
_TRANSPORT_FORM_RE = _re.compile(r"^[a-z0-9][a-z0-9+.-]*::")
_SCHEME_RE = _re.compile(r"^([a-z][a-z0-9+.-]*)://")
#: scp-like ``user@host:path`` (or ``host:path``): the remote is named before the first colon
#: and nothing else uses that shape, so it is a remote, not a path.
_SCP_LIKE_RE = _re.compile(r"^(?:[^:/]+@)?[^:/]+:.+$")
_BRANCH_FORBIDDEN_CHARS = ":~^?*[`"
_WIKI_NOT_WRITABLE = (
    "a wiki-layout source cannot be writable: push is not yet supported for the wiki layout"
)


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
        description=(
            "The git remote: https://, ssh:// or scp-like user@host:path, never with a "
            "credential in it (put the token in a secret and set secret_id). A local path "
            "or file:// url is accepted only with PRIMER_GIT_ALLOW_LOCAL_URLS=1."
        ),
    )
    branch: str | None = Field(
        default=None,
        description="Branch to follow; None = the remote's default branch (pinned at first clone).",
    )
    subdir: str | None = Field(
        default=None,
        description="Only files below this path become documents; document paths are relative to it.",
    )
    layout: Literal["files", "wiki"] = Field(
        default="files",
        description=(
            "How the repository tree maps onto documents: files = one document per included "
            "file; wiki = the platform wiki layout, where a sync rebuilds the collection the "
            "way the boot does (the hand-written pages under subdir are the source of truth, "
            "and the platform's own trees stand). A wiki source cannot be writable: push is "
            "not yet supported for it."
        ),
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
    reserved_prefixes: list[str] = Field(
        default_factory=list,
        description=(
            "Document path prefixes the sync never deletes or rewrites and the push never "
            "sends (spec 4.2): documents the platform itself generates inside the "
            "collection, outside the repository's tree. A prefix reserves its own path "
            "and every path below it."
        ),
    )
    state: CollectionSourceState = Field(
        default_factory=CollectionSourceState,
        description="Read-only sync state, written by the sync engine.",
    )

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str, info: ValidationInfo) -> str:
        """Only remote forms, without a credential (fix round 4).

        The url reaches a git subprocess as one argv item and is stored on the row. A value
        in option position is command execution on the server; a ``<transport>::`` form
        hands the address to a remote helper (``ext`` runs a shell); a password in the
        userinfo lands in the row and in ``ps``; a user, host or path beginning with a dash
        reaches ssh or git in option position (the CVE-2017-1000117 pattern). A local path
        or ``file://`` url reads any repository the server can reach, so it is refused
        unless the operator opts in. Control characters are refused like the branch's, and
        the helper prefix and the scheme are matched case-insensitively, as git reads them.

        A read-back of a stored row keeps the value the write that stored it accepted
        (reading_a_stored_row, fix round 5): the refusal stays on the write path (REST
        bodies and tool arguments are validated with no context) and on the use of the
        value (the syncer re-validates the stored source right before every git call).
        """
        if reading_a_stored_row(info):
            return v
        v = v.strip()
        if not v or any(c.isspace() for c in v):
            raise ValueError("url must be a single non-blank token without spaces")
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("url must not contain control characters")
        if v.startswith("-"):
            raise ValueError("url must not start with -: git would read it as an option")
        # git reads the transport-helper prefix and the scheme case-insensitively, so the
        # validator matches them on the casefolded url (M-2): EXT::sh is a helper form and
        # HTTPS:// is just https. casefold keeps the ASCII match span, so v[m.end():] is safe.
        lc = v.casefold()
        if _TRANSPORT_FORM_RE.match(lc):
            raise ValueError(
                "url must not use a <transport>:: remote-helper form; use https://, ssh:// or user@host:path"
            )
        m = _SCHEME_RE.match(lc)
        if m:
            scheme, rest = m.group(1), v[m.end():]
            if scheme in ("https", "ssh"):
                authority, path = rest.split("/", 1) if "/" in rest else (rest, "")
                at = authority.find("@")
                userinfo = authority[:at] if at != -1 else ""
                host = authority[at + 1:] if at != -1 else authority
                if scheme == "https":
                    if not authority:
                        raise ValueError("url must name a host")
                    if ":" in userinfo:
                        raise ValueError(
                            "an https url must not carry a password or token in its user info; "
                            "put the credential in a secret and set source.secret_id"
                        )
                _refuse_dash_starting((userinfo, host, path))
                return v
            if scheme != "file":
                raise ValueError(
                    "url must be https://, ssh:// or user@host:path; the only other accepted forms "
                    f"are a local path or file:// url with {_GIT_LOCAL_URLS_ENV}=1"
                )
        elif _SCP_LIKE_RE.match(v):
            before, path = v.split(":", 1)
            if "@" in before:
                user, host = before.split("@", 1)
            else:
                user, host = "", before
            _refuse_dash_starting((user, host, path))
            return v
        # A file:// url or a bare path: local, refused by default.
        if not git_local_urls_allowed():
            raise ValueError(
                "a local path or file:// url requires "
                f"{_GIT_LOCAL_URLS_ENV}=1; a source must be https://, ssh:// or user@host:path"
            )
        return v

    @field_validator("branch")
    @classmethod
    def _check_branch(cls, v: str | None, info: ValidationInfo) -> str | None:
        """Git ref-name rules for the values that reach ``--branch``, fetch and push (fix round 4).

        A branch in option position (a leading ``-``) or a ref-name metacharacter would be
        parsed by git, not followed. As with the url, a read-back of a stored row keeps the
        stored value (reading_a_stored_row, fix round 5); the write path and the syncer's
        re-validation before every git call still refuse it.
        """
        if reading_a_stored_row(info):
            return v
        if v is None:
            return v
        if not v or len(v) > 255:
            raise ValueError("branch must be 1 to 255 characters")
        if v.startswith("-"):
            raise ValueError("branch must not start with -: git would read it as an option")
        if ".." in v:
            raise ValueError("branch must not contain ..")
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("branch must not contain whitespace or control characters")
        if any(c in v for c in _BRANCH_FORBIDDEN_CHARS):
            raise ValueError("branch must not contain any of : ~ ^ ? * [ or a backtick")
        if v.endswith("/") or v.endswith(".lock"):
            raise ValueError("branch must not end with / or .lock")
        if "@{" in v:
            raise ValueError("branch must not contain @{}")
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

    @field_validator("reserved_prefixes")
    @classmethod
    def _check_reserved_prefixes(cls, v: list[str]) -> list[str]:
        for prefix in v:
            if (
                not prefix
                or prefix != prefix.strip()
                or prefix.startswith("/")
                or prefix.endswith("/")
                or any(c.isspace() for c in prefix)
            ):
                raise ValueError(
                    f"reserved prefix {prefix!r} must be a relative path: no leading or "
                    "trailing slash and no blanks"
                )
            if not all(prefix.split("/")):
                raise ValueError(f"reserved prefix {prefix!r} must not contain empty segments")
            if ".." in prefix.split("/"):
                raise ValueError(f"reserved prefix {prefix!r} must not contain .. segments")
        return v

    @field_validator("writable")
    @classmethod
    def _check_writable(cls, v: bool, info: ValidationInfo) -> bool:
        """A wiki-layout source is read-only (task 3.2 step B): a sync rebuilds the collection
        from the repository, and there is no push to send the changes back. As with the url and
        the branch, a read-back of a stored row keeps the stored value (reading_a_stored_row)."""
        if reading_a_stored_row(info):
            return v
        if v and info.data.get("layout") == "wiki":
            raise ValueError(_WIKI_NOT_WRITABLE)
        return v

    @field_validator("push_mode")
    @classmethod
    def _check_push_mode(cls, v: "Literal['direct', 'pull_request'] | None", info: ValidationInfo):
        if reading_a_stored_row(info):
            return v
        if v is not None and info.data.get("layout") == "wiki":
            raise ValueError(_WIKI_NOT_WRITABLE)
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
