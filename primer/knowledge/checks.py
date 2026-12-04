"""Pre-write checks for :class:`~primer.model.collection.Collection`, shared by the REST router and the system tools.

``Collection.system`` marks a collection the platform regenerates from its own state (the system map, the catalog, the internal
collections). The platform writes those rows straight to storage, never through the generic CRUD routes or the ``create_collection`` /
``update_collection`` tools, so the flag is not the client's to set: ``DELETE`` refuses a system collection, and while ``system`` was an
ordinary body field a client cleared it with a PUT and then deleted the collection, which the delete cascade empties.

The rule: a create may not set the flag, and an update may not change it (a body that omits it counts as clearing it, because the model
default is false). An update that leaves the flag as it was is fine, so a client that reads a row and writes it back keeps working. The
REST hooks answer 403 and the tools ``type=forbidden``, as for the other platform-owned rules.

The platform's own ids are reserved the same way (ticket 01a16cad): a new collection may not take an id that starts with ``_internal_``
(the internal collections, :data:`primer.model.internal.INTERNAL_COLLECTION_IDS`) or the platform wiki's id
(:data:`primer.knowledge.system_collection.SYSTEM_COLLECTION_ID`), because the boot writes those rows itself and would otherwise meet a
client's row under its id. :func:`check_collection_id` refuses it on create (REST 422 ``collection_id_reserved`` at ``body.id``, tool
``type=validation-error``). Ids are immutable, so an update cannot plant one, and a row an older install already stores under a reserved
id is left alone.
"""

from __future__ import annotations

import re
from typing import Any

from primer.common.entity_checks import EntityCheckError
from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID
from primer.model.collection import Collection, CollectionSourceState
from primer.model.except_ import ConflictError
from primer.model.graph import Graph

SYSTEM_FLAG_PROTECTED = "system_flag_protected"
COLLECTION_ID_INVALID = "collection_id_invalid"
COLLECTION_ID_RESERVED = "collection_id_reserved"
# The internal collections' prefix; the platform wiki's id is the other reserved collection id.
RESERVED_COLLECTION_ID_PREFIX = "_internal_"
GRAPH_ID_INVALID = "graph_id_invalid"
_SLUG_RE = re.compile(r"[a-z0-9._-]+")


def _is_valid_slug_id(value: str) -> bool:
    return bool(_SLUG_RE.fullmatch(value)) and value not in (".", "..")


def is_reserved_collection_id(cid: str) -> bool:
    """Whether ``cid`` is an id the platform keeps for its own collections (an ``_internal_`` prefix or the platform wiki's id)."""
    return cid.startswith(RESERVED_COLLECTION_ID_PREFIX) or cid == SYSTEM_COLLECTION_ID


def check_collection_id(entity: Collection) -> None:
    """Refuse a new collection whose id is not a valid slug ([a-z0-9._-]+, not '.' or '..') or is reserved for the platform.

    Runs on create only, in the client doors (the REST create hook and the system ``create_collection`` tool). The platform's own
    collections are written straight to storage and never pass through it.
    """
    cid = entity.id or ""
    if not _is_valid_slug_id(cid):
        raise EntityCheckError(
            "validation",
            f"{cid!r} is not a valid collection id: it must match [a-z0-9._-]+ and not be '.' or '..'",
            code=COLLECTION_ID_INVALID,
            field="id",
        )
    if is_reserved_collection_id(cid):
        raise EntityCheckError(
            "validation",
            f"{cid!r} is reserved for the platform: a collection id may not start with {RESERVED_COLLECTION_ID_PREFIX!r} (the internal "
            f"collections) or be {SYSTEM_COLLECTION_ID!r} (the platform wiki); choose another id",
            code=COLLECTION_ID_RESERVED,
            field="id",
        )


def check_graph_id(entity: Graph) -> None:
    """Refuse a new graph whose id is not a valid slug ([a-z0-9._-]+, not '.' or '..')."""
    gid = entity.id or ""
    if not _is_valid_slug_id(gid):
        raise EntityCheckError(
            "validation",
            f"{gid!r} is not a valid graph id: it must match [a-z0-9._-]+ and not be '.' or '..'",
            code=GRAPH_ID_INVALID,
            field="id",
        )


def check_collection_system_flag(entity: Collection, existing: Collection | None = None) -> None:
    """Refuse a client write that sets ``system`` on create (``existing`` is ``None``) or changes it on update."""
    if existing is None:
        if entity.system:
            raise EntityCheckError(
                "forbidden",
                "the system flag is set by the platform and cannot be set through the API; create the collection without it",
                code=SYSTEM_FLAG_PROTECTED,
            )
        return
    if entity.system != existing.system:
        kept = "a system collection stays one" if existing.system else "a user collection stays one"
        raise EntityCheckError(
            "forbidden",
            f"the system flag of collection {existing.id!r} cannot be changed through the API ({kept}; "
            "send the stored value, and note that leaving the field out means false)",
            code=SYSTEM_FLAG_PROTECTED,
        )


#: A client write that gives a non-system collection a wiki-layout source
#: (422 / ``validation-error``).
WIKI_LAYOUT_RESERVED = "wiki_layout_reserved"


def check_wiki_layout_reserved(entity: Collection) -> None:
    """Refuse a client write that gives a non-system collection a wiki-layout source (fix round 2, HIGH).

    A sync of a wiki-layout source rebuilds the SYSTEM collection (the boot's own regeneration, injected into the
    syncer), so a user collection with such a source is a platform-wide prompt injection by an unprivileged user:
    only the platform wiki (the system collection) may carry the layout. Runs on create and update, in the client
    doors (the REST hooks and the system tools); the platform writes the system row straight to storage and never
    passes through it, and the syncer re-refuses a stored wiki-layout source of any other collection before any
    git call as the second guard.
    """
    if (
        entity.source is not None
        and entity.source.layout == "wiki"
        and entity.id != SYSTEM_COLLECTION_ID
    ):
        raise EntityCheckError(
            "validation",
            "the wiki layout is reserved for the platform wiki (the system collection)",
            code=WIKI_LAYOUT_RESERVED,
            field="source.layout",
        )





#: A whole-row update that changes ``search`` (403 / ``forbidden``).
COLLECTION_SEARCH_PROTECTED = "collection_search_protected"

#: The read-only refusal of a git-backed collection (spec 3.2), by the code the
#: document doors answer with (403 / ``forbidden``) and the exact spec message.
GIT_COLLECTION_READ_ONLY = "git_collection_read_only"


def git_read_only_message() -> str:
    """The spec 3.2 message, verbatim."""
    return "this collection mirrors a git repository and is read-only"


def is_git_read_only(coll: Collection) -> bool:
    """A git-backed collection whose source is not writable: its documents mirror the
    repository, so the user document doors refuse them (spec 3.2). The platform's own
    paths (the sync engine, the push, the collection CRUD) do not consult this: only
    the ``full`` document doors do. ``getattr`` because the tool door also carries
    Graph rows, which have no ``source``."""
    source = getattr(coll, "source", None)
    return source is not None and not source.writable


#: ``next_fire_at`` is the COLLECTION_SYNC claim lease's schedule (spec 3.2): the platform
#: arms and re-arms it, never the client.
NEXT_FIRE_AT_PROTECTED = "next_fire_at_protected"


def check_collection_next_fire(entity: Collection, existing: Collection | None = None) -> None:
    """Refuse a client create that sets ``next_fire_at`` (spec 3.2): the schedule pointer is minted by the platform when the
    lease is armed. An update may carry the field as it reads it back (the whole-row PUT pattern) and may even nudge the
    pointer: the pointer only times a sync of the collection's own source, which the client already edits through
    ``source.refresh_minutes`` -- so it is not protected the way ``system`` is, and a PUT that omits the field (the model
    default is null) does not 403 a scheduled collection.
    """
    if existing is None and entity.next_fire_at is not None:
        raise EntityCheckError(
            "forbidden",
            "next_fire_at is the git source's sync schedule and is armed by the platform; create the collection without it",
            code=NEXT_FIRE_AT_PROTECTED,
        )


def arm_collection_next_fire(entity: Collection, existing: Collection | None = None) -> None:
    """Arm ``next_fire_at`` from the schedule (brief ruling 3), the platform's own write: now plus the period when the
    schedule is set or changed, null when it is removed or the source dropped, and the existing pointer preserved when
    the schedule is unchanged (the whole-row PUT would otherwise null a platform-armed pointer). ``existing`` is the
    prior row on an update, None on a create.
    """
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    new_src = entity.source
    if existing is None:  # create: arm from the create body's schedule, if any
        if new_src is not None and new_src.refresh_minutes is not None:
            entity.next_fire_at = now + timedelta(minutes=new_src.refresh_minutes)
        else:
            entity.next_fire_at = None
        return
    old_src = existing.source
    old_refresh = old_src.refresh_minutes if old_src is not None else None
    new_refresh = new_src.refresh_minutes if new_src is not None else None
    if new_src is None or new_refresh is None:
        entity.next_fire_at = None  # the source or its schedule went away
    elif new_refresh != old_refresh:
        entity.next_fire_at = now + timedelta(minutes=new_refresh)
    else:
        entity.next_fire_at = existing.next_fire_at  # same schedule: keep the armed pointer


def strip_source_state(entity: Collection, existing: Collection | None = None) -> None:
    """The git source's ``state`` is platform-managed (fix round 1, M1): the client may read it, never
    set it. A create drops the body's copy (the default state stands until the first sync); an update
    keeps the stored one (the whole-row PUT would otherwise let a FULL writer seed a forged status,
    error message, last commit or pending count). The platform's own writes go through ``patch_if``
    set-paths and are untouched.
    """
    if entity.source is None:
        return
    old = existing.source if existing is not None else None
    entity.source.state = old.state if old is not None else CollectionSourceState()


#: The search block's lifecycle fields: the platform writes them, so a body's copy never counts as a change.
_SEARCH_LIFECYCLE = {"state", "error"}


def check_collection_search_unchanged(entity: Collection, existing: Collection) -> None:
    """Refuse a whole-row update that changes ``search``, and keep the stored block (access-control plan P3, Decision 6).

    Search is turned on, reconfigured and off only through ``PUT`` / ``DELETE /v1/collections/{id}/search``: owner-only, and
    the enable validates the providers and backfills the index, which a whole-row write would skip. A body that sends the
    stored configuration back passes, whatever lifecycle (``state``, ``error``) it echoes: the stored block is what is
    written, never the body's copy.
    """

    def _config(search) -> dict | None:
        return None if search is None else search.model_dump(mode="json", exclude=_SEARCH_LIFECYCLE)

    if _config(entity.search) != _config(existing.search):
        raise EntityCheckError(
            "forbidden",
            f"the search of collection {existing.id!r} cannot be changed by replacing the collection: the owner turns it on, "
            "changes it or turns it off with PUT or DELETE /v1/collections/{id}/search. Send the stored search block back "
            "unchanged (leaving it out means no search)",
            code=COLLECTION_SEARCH_PROTECTED,
            field="search",
        )
    entity.search = existing.search


async def check_collection_search_use(entity: Collection, *, storage_provider: Any, person: Any) -> None:
    """Refuse a create whose ``search`` names a provider the saver may not use, with the not-registered answer ``enable_search`` gives
    (security review of P4, finding 2): the same use check, so a body cannot carry what the enable route refuses. A provider that does
    not exist is not this check's (no person: internal callers, unchecked)."""
    from primer.knowledge.lifecycle import validate_search_config
    from primer.knowledge.search_use import unusable_search_provider

    if entity.search is None or person is None or await unusable_search_provider(storage_provider, person, entity.search) is None:
        return
    try:
        await validate_search_config(storage_provider, entity.search, person)
    except ConflictError as exc:
        raise EntityCheckError("conflict", str(exc), field="search") from exc


__all__ = [
    "COLLECTION_ID_INVALID",
    "COLLECTION_SEARCH_PROTECTED",
    "COLLECTION_ID_RESERVED",
    "GRAPH_ID_INVALID",
    "GIT_COLLECTION_READ_ONLY",
    "NEXT_FIRE_AT_PROTECTED",
    "RESERVED_COLLECTION_ID_PREFIX",
    "SYSTEM_FLAG_PROTECTED",
    "check_collection_id",
    "arm_collection_next_fire",
    "check_collection_next_fire",
    "check_collection_search_unchanged",
    "check_collection_search_use",
    "check_collection_system_flag",
    "check_graph_id",
    "git_read_only_message",
    "is_git_read_only",
    "is_reserved_collection_id",
]
