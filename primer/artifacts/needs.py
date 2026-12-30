"""What a page asks for, what its viewer allowed, and which item a call to the API takes."""

from __future__ import annotations

from collections.abc import Sequence

from primer.model.page_artifact import Need, NeedApi, NeedCollection, NeedEverything

# What the item for a collection covers, by method and the rest of the path after /v1/collections/{id}.
_READS = frozenset({
    ("GET", ""), ("GET", "docs"), ("GET", "grep"), ("GET", "documents"), ("GET", "indexed_documents"), ("GET", "search"),
    ("POST", "search"),
})
# Its documents only. Deleting the collection, sharing it or changing how it is searched takes an item for that call.
_CHANGES = frozenset({
    ("POST", "docs"), ("PATCH", "docs"), ("DELETE", "docs"), ("POST", "docs/move"),
    ("PUT", "documents"), ("DELETE", "documents"), ("POST", "documents/move"),
})


def _parameter(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}")


def _covers_one(allowed: Need, wanted: Need) -> bool:
    """Never more than :func:`allows` lets through, or the viewer would not be asked for what is refused then: ``/v1/things/{id}`` does
    not cover ``/v1/things/_types``, and the name alone does not say whether that is a row.
    """
    if isinstance(allowed, NeedEverything):
        return True
    if isinstance(allowed, NeedApi) and isinstance(wanted, NeedApi):
        have, want = allowed.path.split("/"), wanted.path.split("/")
        return allowed.method == wanted.method and len(have) == len(want) and all(
            a == w or (_parameter(a) and _parameter(w)) for a, w in zip(have, want, strict=True)
        )
    if allowed.kind != wanted.kind or allowed.id != wanted.id:
        return False
    return not isinstance(wanted, NeedCollection) or allowed.change or not wanted.change


def covers(allowed: Sequence[Need], wanted: Need) -> bool:
    """Whether one of ``allowed`` is ``wanted`` or more."""
    return any(_covers_one(item, wanted) for item in allowed)


def more_than(new: Sequence[Need], allowed: Sequence[Need]) -> list[Need]:
    """Those of ``new`` that ``allowed`` does not cover, in order, each once."""
    more: list[Need] = []
    for item in new:
        if not covers([*allowed, *more], item):
            more.append(item)
    return more


def item_for(method: str, template: str, path: str) -> Need:
    """The smallest item for a call. ``template`` is the route as the API writes it (``/v1/collections/{collection_id}/docs``), ``path``
    what was asked for (``/v1/collections/sales/docs``).
    """
    if template.startswith("/v1/collections/{"):
        call = (method, "/".join(template.split("/")[4:]))
        if call in _READS or call in _CHANGES:
            return NeedCollection(id=path.split("/")[3], change=call in _CHANGES)
    return NeedApi(method=method, path=template)


def allows(allowed: Sequence[Need], *, method: str, template: str, path: str) -> bool:
    """Whether one of ``allowed`` is for this call.

    An item for the API names one row (``/v1/agents/a1``) or all of them (``/v1/agents/{id}``). A parameter stands for a parameter of the
    route only, so ``/v1/things/{id}`` is not for ``/v1/things/_types``.
    """
    wanted = item_for(method, template, path)
    return any(
        item.method == method and _fits(item.path.split("/"), template.split("/"), path.split("/"))
        if isinstance(item, NeedApi) else _covers_one(item, wanted)
        for item in allowed
    )


def _fits(item: Sequence[str], template: Sequence[str], path: Sequence[str]) -> bool:
    return len(item) == len(template) == len(path) and all(
        (_parameter(i) and _parameter(t)) or i == p for i, t, p in zip(item, template, path, strict=True)
    )


__all__ = ["allows", "covers", "item_for", "more_than"]
