"""The python-toolset management tools: registering python is running python, so the mutators are admin-gated.

Kept out of ``system.py`` so the ``crud`` toolset registers the same handlers under its own scope.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, ValidationError

from primer.access.person import person_for_tool
from primer.access.service import update_keeping_access
from primer.access.policy import require
from primer.model.access import Access, AccessLevel
from primer.model.chat import Tool, ToolCallResult, ToolExample
from primer.model.except_ import AccessDeniedError, ConflictError, NotFoundError
from primer.model.yield_ import ToolContext
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err
from primer.toolset._helpers import ok as _ok
from primer.toolset._system_common import SYSTEM_TOOLSET_ID, _err_from_validation
from primer.toolset._system_guards import refuse_create, toolset_guards
from primer.toolset.internal import ToolHandler
from primer.toolset.tool_docs import inline_unless_documented

if TYPE_CHECKING:
    from primer.api.registries.provider_registry import ProviderRegistry
    from primer.int.storage_provider import StorageProvider


# What the three tools answer when a registry doc does not own the scope: the shapes the ``crud`` doc pins,
# compared with a real result by ``tests/toolset/test_python_toolset_tool_handlers.py``. ``args`` lists
# argument NAMES, not a schema.
_TOOLS_SHAPE = "tools: [{id, yields, timeout_seconds, args}]"
_TOOLS_NOTE = (
    "Each entry of ``tools`` is one tool the source derives: ``yields`` says whether it "
    "pauses the turn, ``timeout_seconds`` is its wall-clock ceiling, and ``args`` is the "
    "list of its argument names, not a schema (``describe_tool`` gives the schema)."
)
_REGISTRATION_FAILURE = (
    "A source that does not register returns ``{ok: false, error, field, lineno}`` (a "
    "result, not an error) and %s."
)
_NOT_PYTHON_NOTE = (
    "The id of a toolset that is not a Python toolset returns ``type=validation-error``."
)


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
    toolset_id: str = SYSTEM_TOOLSET_ID,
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
        refusal = refuse_create(guards, row)
        if refusal is not None:
            return refusal
        try:
            tools = _derived(
                args.source, args.toolset_id, args.default_timeout_seconds
            )
        except RegistrationError as exc:
            return _ok(
                {"ok": False, "error": str(exc), "field": exc.field,
                 "lineno": exc.lineno}
            )
        await storage_provider.get_storage(Toolset).create(row)
        return _ok({"ok": True, "toolset_id": args.toolset_id, "tools": tools})

    async def _update_python_toolset_source_handler(args_json: dict, ctx: ToolContext | None = None):
        from primer.model.providers.toolset import Toolset
        from primer.toolset.python_runner.registration import RegistrationError
        from primer.toolset.toolset_checks import own_python_source_version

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
        refusal = _refuse_unless_python(existing)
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
        own_python_source_version(updated, existing)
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
                required_role="admin",
                **inline_unless_documented(
                    toolset_id,
                    "create_python_toolset",
                    purpose=(
                        "Register a python module as a toolset so its functions "
                        "become callable tools."
                    ),
                    when=(
                        "Use when you need a capability that is easier to express "
                        "as a python function than to assemble from existing "
                        "tools. Every @primer_tool function needs a docstring "
                        "with a 'Use when' line and a documented entry per "
                        "argument, or registration fails and names the offending "
                        "parameter. "
                        + _REGISTRATION_FAILURE % "stores nothing"
                        + " "
                        + _TOOLS_NOTE
                    ),
                    examples=[
                        ToolExample(
                            args={
                                "toolset_id": "my-tools",
                                "source": (
                                    "@primer_tool()\n"
                                    "def greet(name: str) -> str:\n"
                                    '    """Greet a person.\n\n'
                                    "    Use when greeting someone.\n\n"
                                    '    Args:\n        name: Who to greet.\n    """\n'
                                    "    return 'hi ' + name\n"
                                ),
                            },
                            returns=f"``{{ok: true, toolset_id, {_TOOLS_SHAPE}}}``",
                        )
                    ],
                ),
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
                required_role="admin",
                # A row write THEN a registry cache eviction, no transaction between (the shape of the system toolset's hooked
                # updates, see tests/toolset/test_interruptible_declarations.py). Unconditional: the app wiring always passes the
                # registry, and a standalone build merely over-declares, which is the safe side of "when unsure".
                interruptible=False,
                **inline_unless_documented(
                    toolset_id,
                    "update_python_toolset_source",
                    purpose="Replace a python toolset's module source.",
                    when=(
                        "Use when a python tool needs changing. When the new source "
                        "differs from the stored one, ``source_version`` goes up by "
                        "one, and a call parked in one of the toolset's tools no "
                        "longer resumes: when it is answered, it ends with an error "
                        "that names both versions, and the answer is not applied. "
                        "The same source keeps the version, so a parked call still "
                        "resumes. The running toolset is dropped from the registry's "
                        "cache, so the next call resolves the new source. "
                        + _NOT_PYTHON_NOTE
                        + " An unknown id returns ``{ok: false, error: not-found}``. "
                        + _REGISTRATION_FAILURE % "changes nothing"
                        + " "
                        + _TOOLS_NOTE
                    ),
                    examples=[
                        ToolExample(
                            args={
                                "toolset_id": "my-tools",
                                "source": "# new source\n",
                            },
                            returns=(
                                "``{ok: true, toolset_id, source_version, "
                                f"{_TOOLS_SHAPE}}}``"
                            ),
                        )
                    ],
                ),
            ),
            _update_python_toolset_source_handler,
        ),
        "list_python_tools": (
            make_tool(
                id="list_python_tools",
                toolset_id=toolset_id,
                args_schema=_ListPythonToolsArgs.model_json_schema(),
                required_role="user",
                **inline_unless_documented(
                    toolset_id,
                    "list_python_tools",
                    purpose=(
                        "List the tools a python toolset's source currently "
                        "derives."
                    ),
                    when=(
                        "Use when you want to see what a python toolset exposes, "
                        "including whether each tool yields and what arguments it "
                        "takes, without calling any of them. It only reads. "
                        + _TOOLS_NOTE
                        + " "
                        + _NOT_PYTHON_NOTE
                        + " An unknown id returns ``{ok: false, error: not-found}``, "
                        "and a stored source that no longer registers returns "
                        "``{ok: false, error}``."
                    ),
                    examples=[
                        ToolExample(
                            args={"toolset_id": "my-tools"},
                            returns=f"``{{ok: true, toolset_id, {_TOOLS_SHAPE}}}``",
                        )
                    ],
                ),
            ),
            _list_python_tools_handler,
        ),
    }


__all__ = ["build_python_toolset_tools"]
