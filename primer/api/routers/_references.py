"""Declarative reference-integrity blocks for DELETE: :func:`build_reference_block_hook` turns checks into an
``on_pre_delete`` hook.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from primer.model.except_ import ConflictError
from primer.model.storage import Op
from primer.access.person import person_from_request
from primer.storage.references import Lookup, ReferenceSpec, first_referencing_row, referenced_by_text


@dataclass(frozen=True)
class ReferenceCheck:
    """A parent must not be deleted while a child row still references it.

    Parameters
    ----------
    child_kind:
        The child's name, used in the 409 message.
    child_storage:
        ``(request) -> storage`` with an async ``find``, typically a dependency.
    child_field:
        The child's foreign-key field; set by the router author, never by input.
    op:
        ``Op.EQ`` (default), or ``Op.CONTAINS`` for a list field, which also allows a self-referential check.
    error_code:
        Leads the 409 message; default ``"in_use_by"``.
    lookup:
        For a reference a field query cannot express: async ``(child storage, parent id) -> row | None``. Replaces
        ``child_field``/``op``. See :mod:`primer.storage.references`.
    """

    child_kind: str
    child_storage: Callable[[Request], Any]
    child_field: str
    op: Op = field(default=Op.EQ)
    error_code: str = field(default="in_use_by")
    lookup: Lookup | None = field(default=None)

    @classmethod
    def from_spec(cls, spec: ReferenceSpec) -> "ReferenceCheck":
        """Build the check for a declaration shared with the system tools (:mod:`primer.storage.references`)."""

        # Not ``_storage``: tests/_support/session_writer_scan.py resolves a ``self._storage()`` call by name.
        def _child_storage_of(request: Request) -> Any:
            return request.app.state.storage_provider.get_storage(spec.child_model)

        return cls(
            child_kind=spec.child_kind,
            child_storage=_child_storage_of,
            child_field=spec.child_field,
            op=spec.op,
            lookup=spec.lookup,
        )


def build_reference_block_hook(
    checks: Sequence[ReferenceCheck],
) -> Callable[[Any, Request], Any]:
    """An async ``(entity, request)`` pre-delete hook enforcing *checks* in order.

    The first referencing child raises :class:`~primer.model.except_.ConflictError` (409), naming it only if the caller
    can read it.
    """

    async def _hook(entity: Any, request: Request) -> None:
        entity_id: str = entity.id
        for check in checks:
            storage = check.child_storage(request)
            # The query is shared with the system CRUD tools (primer.storage.references), so the two surfaces cannot
            # drift on how a reference is looked for.
            if check.lookup is not None:
                child = await check.lookup(storage, entity_id)
            else:
                child = await first_referencing_row(
                    storage, field=check.child_field, op=check.op, parent_id=entity_id,
                )
            if child is not None:
                # The message names the blocking child only when the caller can read it, so no unseen row is revealed.
                raise ConflictError(await referenced_by_text(
                    getattr(request.app.state, "storage_provider", None), person_from_request(request), error_code=check.error_code,
                    child_kind=check.child_kind, parent_id=entity_id, child=child,
                ))

    return _hook


__all__ = ["ReferenceCheck", "build_reference_block_hook"]
