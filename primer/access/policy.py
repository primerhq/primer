"""The access policy: levels, enforcement and the list predicate.

No level at all answers ``NotFoundError``, exactly like a missing row; too low a level answers ``AccessDeniedError``.
Lists filter in the storage query (:func:`visible_predicate` over the indexed ``access.members``), never a fetched page
in Python.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from primer.access.person import Person
from primer.model.access import Access, AccessLevel, LEVEL_RANK, TOOLS_PUBLIC_TOKEN
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.storage import FieldRef, IdsOf, OffsetPage, Op, Predicate, Value

if TYPE_CHECKING:
    from primer.int.storage import Storage

_MEMBERS = "access.members"
_PUBLIC_TOKEN = "public"
_NO_MATCH_TOKEN = "__none__"
#: ``OffsetPage.length`` is bounded to 200; the page size the id-set walk uses.
_PAGE_SIZE = 200


def _contains(value: str) -> Predicate:
    """``access.members`` CONTAINS ``value``: JSONB array membership, GIN-backed."""
    return Predicate(
        left=FieldRef(name=_MEMBERS), op=Op.CONTAINS, right=Value(value=value)
    )


def member_predicate(user_id: str) -> Predicate:
    """``access.members`` CONTAINS ``u:<user_id>``: the rows that name a user as an owner or a grantee (GIN-backed)."""
    return _contains(f"u:{user_id}")


def level_of(person: Person, access: Access) -> AccessLevel | None:
    """The level ``person`` holds, or ``None``. Admins and the system principal own everything, a ``restricted`` person
    holds nothing; otherwise owner, then their grant, then ``public`` (``read`` for every full user).
    """
    if person.is_admin:
        return AccessLevel.OWNER
    if not person.is_full_user:
        return None
    if person.user_id is not None:
        if person.user_id in access.owners:
            return AccessLevel.OWNER
        grant = access.grants.get(person.user_id)
        if grant is not None:
            return AccessLevel(grant)
    if access.public:
        return AccessLevel.READ
    return None


def require(person: Person, access: Access, need: AccessLevel, *, what: str) -> AccessLevel:
    """Require at least ``need`` and return the held level. None raises ``NotFoundError`` (indistinguishable from a
    missing row); too low raises ``AccessDeniedError``.
    """
    have = level_of(person, access)
    if have is None:
        raise NotFoundError(f"{what} does not exist")
    if LEVEL_RANK[have] < LEVEL_RANK[need]:
        raise AccessDeniedError(f"{what} needs {need} access")
    return have


def visible_predicate(person: Person) -> Predicate | None:
    """The predicate a person's lists filter on, ``None`` for admins.

    A full user matches their id or ``"public"`` in ``access.members`` (no user id: public only); anyone else matches
    nothing, never an unfiltered list.
    """
    if person.is_admin:
        return None
    if person.is_full_user:
        terms = []
        if person.user_id is not None:
            terms.append(_contains(f"u:{person.user_id}"))
        terms.append(_contains(_PUBLIC_TOKEN))
        combined = terms[-1]
        for term in reversed(terms[:-1]):
            combined = Predicate(left=term, op=Op.OR, right=combined)
        return combined
    return _contains(_NO_MATCH_TOKEN)


async def readable_ids(
    storage: "Storage[Any]", person: Person, need: AccessLevel = AccessLevel.READ
) -> list[str] | None:
    """Ids of the owned rows ``person`` holds at least ``need`` on (public counts as read), or ``None`` for admins. An
    inherited kind's read-level list uses :func:`readable_parent_filter`.
    """
    if person.is_admin:
        return None
    predicate = visible_predicate(person)
    need_rank = LEVEL_RANK[need]
    finder = getattr(storage, "find_ids", None)
    if finder is None:  # a storage double without find_ids: read full pages, as every storage did before
        return await _readable_ids_by_pages(storage, person, predicate, need_rank)
    ids: list[str] = []
    for row_id, raw in await finder(predicate):
        held = level_of(person, Access.model_validate(raw or {}))
        if held is not None and LEVEL_RANK[held] >= need_rank:
            ids.append(row_id)
    return ids


async def _readable_ids_by_pages(storage: "Storage[Any]", person: Person, predicate: Predicate | None, need_rank: int) -> list[str]:
    ids: list[str] = []
    offset = 0
    while True:
        items = (await storage.find(predicate, OffsetPage(offset=offset, length=_PAGE_SIZE))).items
        for row in items:
            held = level_of(person, row.access)
            if held is not None and LEVEL_RANK[held] >= need_rank:
                ids.append(row.id)
        if len(items) < _PAGE_SIZE:
            return ids
        offset += _PAGE_SIZE


async def readable_parent_filter(parents: "Storage[Any]", model: type, person: Person, field: str) -> Predicate | None:
    """``field IN <ids of the parents person reads>``, the list filter of a kind that inherits its parent's access;
    ``None`` for admins.

    Read level only (above it, use :func:`readable_ids`). A subquery where the backend supports one, so the ids stay in
    the database; otherwise they are read first.
    """
    if person.is_admin:
        return None
    if getattr(parents, "supports_ids_of", False) is True:
        right: Value = IdsOf(model=model, where=visible_predicate(person))
    else:
        right = Value(value=await readable_ids(parents, person))
    return Predicate(left=FieldRef(name=field), op=Op.IN, right=right)


def may_use_tool(person: Person, access: Access, tool_name: str) -> bool:
    """A level on the row gives every tool; otherwise a full user may use exactly the tools the row marks public."""
    if level_of(person, access) is not None:
        return True
    return person.is_full_user and tool_name in access.public_tools


def catalogue_predicate(person: Person) -> Predicate | None:
    """Rows the person can see plus rows with public tools (``None`` for admins). The caller shows only the public tools
    of a row it holds no level on.
    """
    if person.is_admin:
        return None
    visible = visible_predicate(person)
    if not person.is_full_user:
        return visible
    return Predicate(left=visible, op=Op.OR, right=_contains(TOOLS_PUBLIC_TOKEN))


def tool_is_public(access: Access, tool_name: str) -> bool:
    """Whether ``tool_name`` is public on ``access``."""
    return access.public or tool_name in access.public_tools
