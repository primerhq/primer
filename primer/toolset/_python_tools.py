"""The python-toolset management tools. Who may write one is the toolset router's rule (``toolset_admin_reason``).

Kept out of ``system.py`` so the ``crud`` toolset registers the same handlers under its own scope.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, ValidationError

from primer.access.person import person_for_tool
from primer.access.service import update_keeping_access
from primer.common.entity_checks import EntityCheckError
from primer.access.policy import require
from primer.model.access import Access, AccessLevel
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import AccessDeniedError, ConflictError, NotFoundError
from primer.model.yield_ import ToolContext
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err
from primer.toolset._helpers import ok as _ok
from primer.toolset._system_common import _err_from_validation
from primer.toolset._system_guards import refuse_create, toolset_guards
from primer.toolset.internal import ToolHandler
from primer.toolset.toolset_checks import check_new_toolset_id, own_python_fields, toolset_admin_reason

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.api.registries.provider_registry import ProviderRegistry
    from primer.int.storage_provider import StorageProvider
    from primer.model.provider import Toolset


class _CreatePythonToolsetArgs(BaseModel):
    toolset_id: str = Field(
        ..., min_length=1, description="Id for the new python toolset."
    )
    source: str = Field(
        ...,
        min_length=1,
        description=(
            "Python module source. Every @primer_tool function in it "
            "becomes a tool."
        ),
    )
    default_timeout_seconds: float = Field(
        default=30.0,
        gt=0.0,
        le=300.0,
        description="Wall-clock ceiling for tools that declare none.",
    )


class _UpdatePythonToolsetSourceArgs(BaseModel):
    toolset_id: str = Field(
        ..., min_length=1, description="Id of the python toolset to edit."
    )
    source: str = Field(
        ..., min_length=1, description="Replacement module source."
    )


class _ListPythonToolsArgs(BaseModel):
    toolset_id: str = Field(
        ..., min_length=1, description="Id of the python toolset to inspect."
    )


def _refuse_unless_python(existing) -> ToolCallResult | None:
    """The answer for a stored toolset that is not a Python toolset (its config has no ``source``), or
    ``None`` for one that is.
    """
    from primer.model.providers.toolset import ToolsetProviderType

    if existing.provider == ToolsetProviderType.PYTHON:
        return None
    return _err(
        f"toolset {existing.id!r} is not a Python toolset (its provider is "
        f"{existing.provider.value!r}); pass the id of a Python toolset",
        error_type="validation-error",
    )


def _refuse_the_writer(row: Toolset, person: Person) -> ToolCallResult | None:
    """The answer when the write of a python toolset is an admin's and ``person`` is none, as the REST routes give it."""
    reason = None if person.is_admin else toolset_admin_reason(row, None, person)
    return _err(reason, error_type="forbidden") if reason else None


def _derived(source: str, toolset_id: str, timeout: float) -> list[dict]:
    from primer.toolset.python_runner.registration import register_module

    return [
        {
            "id": reg.tool.id,
            "yields": reg.tool.yields,
            "timeout_seconds": reg.timeout_seconds,
            "args": sorted(reg.tool.args_schema.get("properties", {})),
        }
        for reg in register_module(source, toolset_id, timeout)
    ]


def build_python_toolset_tools(
    *,
    storage_provider: "StorageProvider",
    toolset_id: str,
    provider_registry: "ProviderRegistry | None" = None,
) -> dict[str, tuple[Tool, ToolHandler]]:
    """Build the three python-toolset management tools under ``toolset_id``.

    They write Toolset rows directly, so they apply the toolset router's guards
    (:func:`~primer.toolset._system_guards.toolset_guards`): a reserved scope id cannot be created and a toolset that is
    not a Python toolset is refused (``validation-error``); registration failures and unknown ids keep their untyped
    ``{"ok": false, ...}`` answers. An unchanged source keeps ``source_version``, as the REST route does. An update
    evicts the adapter cached in ``provider_registry``; ``None`` only in standalone builds.
    """
    guards = toolset_guards()

    async def _create_python_toolset_handler(args_json: dict, ctx: ToolContext | None = None):
        from primer.model.providers.toolset import (
            PythonConfig,
            Toolset,
            ToolsetProviderType,
        )
        from primer.toolset.python_runner.registration import RegistrationError

        try:
            args = _CreatePythonToolsetArgs.model_validate(args_json)
        except ValidationError as exc:
            return _err_from_validation(exc)
        row = Toolset(
            id=args.toolset_id,
            provider=ToolsetProviderType.PYTHON,
            config=PythonConfig(
                source=args.source,
                source_version=1,
                default_timeout_seconds=args.default_timeout_seconds,
            ),
        )
        # The run's initiator owns the new row; an identity-less run (admin / system) stores it admin-managed.
        person = person_for_tool(ctx)
        row.access = Access.owned_by(person.user_id) if person.user_id is not None else Access()
        # Refused BEFORE registration: no code of a refused toolset is parsed.
        refusal = _refuse_the_writer(row, person) or refuse_create(guards, row)
        if refusal is not None:
            return refusal
        try:
            check_new_toolset_id(row)
            tools = _derived(
                args.source, args.toolset_id, args.default_timeout_seconds
            )
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        except RegistrationError as exc:
            return _ok(
                {"ok": False, "error": str(exc), "field": exc.field,
                 "lineno": exc.lineno}
            )
        own_python_fields(row, None, person)
        await storage_provider.get_storage(Toolset).create(row)
        return _ok({"ok": True, "toolset_id": args.toolset_id, "tools": tools})

    async def _update_python_toolset_source_handler(args_json: dict, ctx: ToolContext | None = None):
        from primer.model.providers.toolset import Toolset
        from primer.toolset.python_runner.registration import RegistrationError

        try:
            args = _UpdatePythonToolsetSourceArgs.model_validate(args_json)
        except ValidationError as exc:
            return _err_from_validation(exc)
        store = storage_provider.get_storage(Toolset)
        existing = await store.get(args.toolset_id)
        if existing is None:
            return _ok({"ok": False, "error": "not-found"})
        # A row the caller holds no level on answers exactly as a missing one, and a level below full is refused
        # before the toolset is judged.
        person = person_for_tool(ctx)
        try:
            require(person, existing.access, AccessLevel.FULL, what=f"toolset {args.toolset_id!r}")
        except NotFoundError:
            return _ok({"ok": False, "error": "not-found"})
        except AccessDeniedError as exc:
            return _err(exc.message, error_type="forbidden")
        refusal = _refuse_unless_python(existing) or _refuse_the_writer(existing, person)
        if refusal is not None:
            return refusal
        try:
            tools = _derived(
                args.source,
                args.toolset_id,
                existing.config.default_timeout_seconds,
            )
        except RegistrationError as exc:
            return _ok(
                {"ok": False, "error": str(exc), "field": exc.field,
                 "lineno": exc.lineno}
            )
        updated = existing.model_copy(deep=True)
        updated.config.source = args.source
        # The REST route's rule, through the same helper: the version moves only when the source does, so a
        # parked call stays resumable.
        own_python_fields(updated, existing, person)
        try:
            # Guarded on the stored sharing's rev (a share changed meanwhile is a conflict, never a resurrected grant).
            await update_keeping_access(store, updated, existing, what=f"toolset {args.toolset_id!r}")
        except ConflictError as exc:
            return _err(str(exc), error_type="conflict")
        if provider_registry is not None:
            # The registry caches the adapter built from the row at first use, and the python adapter registers its tools from
            # ``config.source`` when it is built, so without this the OLD source keeps serving until a restart. Same call the
            # toolset router makes on every update (``_invalidate_toolset``); it publishes on the invalidation bus when one is bound.
            await provider_registry.invalidate_toolset(args.toolset_id)
        return _ok(
            {
                "ok": True,
                "toolset_id": args.toolset_id,
                "source_version": updated.config.source_version,
                "tools": tools,
            }
        )

    async def _list_python_tools_handler(args_json: dict, ctx: ToolContext | None = None):
        from primer.model.providers.toolset import Toolset
        from primer.toolset.python_runner.registration import RegistrationError

        try:
            args = _ListPythonToolsArgs.model_validate(args_json)
        except ValidationError as exc:
            return _err_from_validation(exc)
        existing = await storage_provider.get_storage(Toolset).get(
            args.toolset_id
        )
        if existing is None:
            return _ok({"ok": False, "error": "not-found"})
        # A row the caller may not read answers exactly as a missing one.
        person = person_for_tool(ctx)
        try:
            require(person, existing.access, AccessLevel.READ, what=f"toolset {args.toolset_id!r}")
        except NotFoundError:
            return _ok({"ok": False, "error": "not-found"})
        refusal = _refuse_unless_python(existing)
        if refusal is not None:
            return refusal
        try:
            tools = _derived(
                existing.config.source,
                args.toolset_id,
                existing.config.default_timeout_seconds,
            )
        except RegistrationError as exc:
            return _ok({"ok": False, "error": str(exc)})
        return _ok({"ok": True, "toolset_id": args.toolset_id, "tools": tools})

    return {
        "create_python_toolset": (
            make_tool(
                id="create_python_toolset",
                toolset_id=toolset_id,
                args_schema=_CreatePythonToolsetArgs.model_json_schema(),
                required_role="user",
            ),
            _create_python_toolset_handler,
        ),
        "update_python_toolset_source": (
            make_tool(
                id="update_python_toolset_source",
                toolset_id=toolset_id,
                args_schema=(
                    _UpdatePythonToolsetSourceArgs.model_json_schema()
                ),
                required_role="user",
                # A row write THEN a registry cache eviction, no transaction between (the shape of the system toolset's hooked
                # updates, see tests/toolset/test_interruptible_declarations.py). Unconditional: the app wiring always passes the
                # registry, and a standalone build merely over-declares, which is the safe side of "when unsure".
                interruptible=False,
            ),
            _update_python_toolset_source_handler,
        ),
        "list_python_tools": (
            make_tool(
                id="list_python_tools",
                toolset_id=toolset_id,
                args_schema=_ListPythonToolsArgs.model_json_schema(),
                required_role="user",
            ),
            _list_python_tools_handler,
        ),
    }


__all__ = ["build_python_toolset_tools"]
