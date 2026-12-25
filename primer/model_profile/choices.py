"""The model profiles a signed-in user may see: id, description, kind and context length, never the provider or the
config (audit G3-02). ``GET /v1/model_profiles`` is admin-only because a profile is provider configuration; the
console's agent form and user-role agent writers need the ids, so ``GET /v1/model_profiles/choices`` and the
``system::list_model_profile_choices`` tool answer from here.
"""

from __future__ import annotations

from typing import Any

from primer.access.person import Person
from primer.access.policy import visible_predicate
from primer.model.model_profile import ModelProfile, ModelProfileChoice
from primer.model.storage import CursorPage, CursorPageResponse, OffsetPage, OffsetPageResponse, OrderBy

# The one order: by id. A user picks a profile by its id, and a cursor carries the keys its own request sorts by.
_ORDER = [OrderBy(field="id", direction="asc")]


def model_profile_choice(row: ModelProfile) -> ModelProfileChoice:
    """The choice a profile row is listed as: its id, description, kind and stored context length."""
    return ModelProfileChoice(id=row.id, description=row.description, kind=row.kind, context_length=row.context_length)


async def list_model_profile_choices(
    storage: Any, page: OffsetPage | CursorPage, person: Person | None = None,
) -> OffsetPageResponse[ModelProfileChoice] | CursorPageResponse[ModelProfileChoice]:
    """One page of the profiles in ``storage``, sorted by id, each as a :class:`ModelProfileChoice`.

    The page answers in the shape of the request: ``{offset, length, total, items}`` for an offset page and ``{next_cursor, items}``
    for a cursor page, as ``GET /v1/model_profiles`` does.
    """
    # A person is offered the profiles they may use (a use grant, or public; admins all): the filter runs in the storage query.
    visible = visible_predicate(person) if person is not None else None
    resp = await storage.list(page, order_by=_ORDER) if visible is None else await storage.find(visible, page, order_by=_ORDER)
    items = [model_profile_choice(row) for row in resp.items]
    if isinstance(resp, CursorPageResponse):
        return CursorPageResponse[ModelProfileChoice](next_cursor=resp.next_cursor, items=items)
    return OffsetPageResponse[ModelProfileChoice](offset=resp.offset, length=resp.length, total=resp.total, items=items)


__all__ = ["list_model_profile_choices", "model_profile_choice"]
