"""Guards the system CRUD tools share with the REST routers: managed rows are read-only, reserved ids cannot be created
or deleted, and a referenced row cannot be deleted. Each check returns a refusal or ``None``.

One is STRICTER than REST on purpose: an update that SETS the managed field on a row without one is refused, as a
tool must not claim a row.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from primer.model.chat import ToolCallResult
from primer.model.storage import Op
from primer.model.tool_approval import ToolApprovalPolicy
from primer.storage.references import (
    AGENT_REFERENCES,
    GRAPH_REFERENCES,
    Lookup,
    ReferenceSpec,
    default_agent_refusal,
    first_referencing_row,
    referenced_by_text,
)
from primer.toolset._helpers import err as _err

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


@dataclass(frozen=True)
class ToolReference:
    """A child kind that blocks its parent's deletion while a row references it: REST's ``ReferenceCheck``, with a model
    class in place of its storage callable (a tool has no Request).
    """

    child_kind: str
    child_model: type
    child_field: str
    op: Op = Op.EQ
    error_code: str = "in_use_by"
    lookup: Lookup | None = None

    @classmethod
    def from_spec(cls, spec: ReferenceSpec) -> "ToolReference":
        """Build the reference for a declaration shared with the REST routers (:mod:`primer.storage.references`)."""
        return cls(spec.child_kind, spec.child_model, spec.child_field, spec.op, lookup=spec.lookup)


@dataclass(frozen=True)
class CrudGuards:
    """What the REST router for one entity guards, declared for its system tools. All empty means "no guards"."""

    kind: str = "entity"
    managed_by_field: str | None = None
    reserved_create_ids: frozenset[str] = frozenset()
    reserved_update_ids: frozenset[str] = frozenset()
    reserved_delete_ids: frozenset[str] = frozenset()
    references: tuple[ToolReference, ...] = field(default_factory=tuple)
    # Delete blocks that are not a child row: ``async (storage_provider, entity) -> refusal | None``, run after
    # ``references``, as REST does.
    delete_blockers: tuple[Callable[[Any, Any], Awaitable[str | None]], ...] = field(default_factory=tuple)
    # A save-time check on the body: ``(entity) -> refusal sentence | None``, run on create and on update (the REST router's pre-save hook).
    validate: Callable[[Any], str | None] | None = None


def refuse_create(guards: CrudGuards, entity: Any) -> ToolCallResult | None:
    if guards.managed_by_field is not None and getattr(entity, guards.managed_by_field, None) is not None:
        return _err(
            f"{guards.managed_by_field} is set by the system that manages a {guards.kind} and cannot be set here",
            error_type="bad-request",
        )
    if entity.id in guards.reserved_create_ids:
        return _err(
            f"id {entity.id!r} is reserved and cannot be created via the API (reserved: {sorted(guards.reserved_create_ids)})",
            error_type="conflict",
        )
    return _refuse_invalid(guards, entity)


def _refuse_invalid(guards: CrudGuards, entity: Any) -> ToolCallResult | None:
    sentence = guards.validate(entity) if guards.validate is not None else None
    return None if sentence is None else _err(sentence, error_type="validation-error")


def refuse_update(guards: CrudGuards, entity: Any, existing: Any) -> ToolCallResult | None:
    # Reserved rows are re-created from config on boot, so changing one desyncs the runtime. (Provider routers allow
    # it: they declare no ids.)
    if existing.id in guards.reserved_update_ids:
        return _err(f"id {existing.id!r} is a reserved {guards.kind} and cannot be updated", error_type="forbidden")
    managed = guards.managed_by_field
    if managed is None:
        return _refuse_invalid(guards, entity)
    current = getattr(existing, managed, None)
    if current is not None:
        return _err(
            f"this {guards.kind} is managed via {managed}={current!r}; update it through the managing system instead",
            error_type="conflict",
        )
    if getattr(entity, managed, None) is not None:
        return _err(
            f"{managed} is set by the system that manages a {guards.kind} and cannot be set by an update",
            error_type="bad-request",
        )
    return _refuse_invalid(guards, entity)


def refuse_delete_id(guards: CrudGuards, entity_id: str) -> ToolCallResult | None:
    """Checked BEFORE the row lookup, as REST's ``on_pre_delete_id``: a reserved id is protected whether or not a row exists."""
    if entity_id in guards.reserved_delete_ids:
        return _err(f"id {entity_id!r} is a reserved {guards.kind} and cannot be deleted", error_type="forbidden")
    return None


def refuse_delete(guards: CrudGuards, existing: Any) -> ToolCallResult | None:
    managed = guards.managed_by_field
    if managed is not None and getattr(existing, managed, None) is not None:
        return _err(
            f"this {guards.kind} is managed via {managed}={getattr(existing, managed)!r}; "
            "delete it through the managing system instead",
            error_type="conflict",
        )
    return None


async def refuse_delete_if_referenced(
    guards: CrudGuards, existing: Any, storage_provider: "StorageProvider", person: Any,
) -> ToolCallResult | None:
    """The first child kind that still references ``existing`` blocks the delete, as REST's reference-block hook, in its words."""
    for reference in guards.references:
        storage = storage_provider.get_storage(reference.child_model)
        if reference.lookup is not None:
            child = await reference.lookup(storage, existing.id)
        else:
            child = await first_referencing_row(
                storage, field=reference.child_field, op=reference.op, parent_id=existing.id,
            )
        if child is not None:
            return _err(
                await referenced_by_text(
                    storage_provider, person, error_code=reference.error_code, child_kind=reference.child_kind,
                    parent_id=existing.id, child=child,
                ),
                error_type="conflict",
            )
    for blocker in guards.delete_blockers:
        refusal = await blocker(storage_provider, existing)
        if refusal is not None:
            return _err(refusal, error_type="conflict")
    return None


async def _default_agent_blocker(storage_provider: Any, existing: Any) -> str | None:
    """Refuse to delete the current default agent, except the seeded primer agent (the REST route
    asks the same function).
    """
    # Function-local: ``primer.bootstrap`` imports the toolset layer, so a module-level import here would be a cycle.
    from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT

    return await default_agent_refusal(storage_provider, existing.id, exempt=RESERVED_PRIMER_AGENT)


# The two entities whose tools more than one toolset exposes. The tool factory defaults to NO guards, so every caller
# of ``_crud_tools_for`` passes ``guards=`` (a test requires it). Delete blocks come from
# :mod:`primer.storage.references`, as the routers' do.
AGENT_GUARDS = CrudGuards(
    kind="agent",
    references=tuple(ToolReference.from_spec(s) for s in AGENT_REFERENCES),
    delete_blockers=(_default_agent_blocker,),
)
GRAPH_GUARDS = CrudGuards(
    kind="graph", references=tuple(ToolReference.from_spec(s) for s in GRAPH_REFERENCES),
)


def toolset_guards() -> CrudGuards:
    """The Toolset declaration, shared by the system toolset's table and the python-toolset tools, which write Toolset
    rows directly. Its reserved ids are the REST create hook's, so the two cannot drift.

    A function, not a constant: ``provider_registry`` imports toolsets, so a module-level import is a cycle.
    """
    from primer.api.registries.provider_registry import RESERVED_TOOLSET_ROW_IDS

    return CrudGuards(
        kind="toolset",
        reserved_create_ids=RESERVED_TOOLSET_ROW_IDS,
        references=(ToolReference("tool_approval_policy", ToolApprovalPolicy, "toolset_id"),),
    )


__all__ = [
    "AGENT_GUARDS",
    "GRAPH_GUARDS",
    "CrudGuards",
    "ToolReference",
    "refuse_create",
    "refuse_delete",
    "refuse_delete_id",
    "refuse_delete_if_referenced",
    "refuse_update",
    "toolset_guards",
]
