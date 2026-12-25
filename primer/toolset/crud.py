"""The ``crud`` toolset: the writes that build the platform (agents, graphs, triggers, Python toolsets), in one
scope for approval gates.

The seeded primer agent does not hold it. The handlers are the system and trigger toolsets' own, so a write gated here
must be gated on their twins too (:data:`CRUD_TWINS`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Set
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from primer.agent.agent_checks import AGENT_WRITE_NOTE, agent_pre_checks, check_graph_node_profiles
from primer.common.preview_paths import missing_paths
from primer.model.agent import Agent
from primer.model.chat import Tool
from primer.model.graph import Graph
from primer.model.tool_approval import ApproverSpec, PolicyApprovalConfig, RequiredApprovalConfig
from primer.session.approvers import ADMIN_ONLY_SPEC
from primer.toolset._python_tools import build_python_toolset_tools
from primer.toolset._system_common import SYSTEM_TOOLSET_ID
from primer.toolset._system_crud import _crud_tools_for
from primer.toolset._system_guards import AGENT_GUARDS, GRAPH_GUARDS
from primer.toolset.admin_gates import ADMIN_GATES
from primer.toolset.internal import InternalToolsetProvider, ToolHandler
from primer.toolset.trigger import (
    TRIGGER_TOOLSET_ID,
    TOOL_CREATE as _TRIGGER_CREATE,
    TOOL_UPDATE as _TRIGGER_UPDATE,
    _make_create_handler as _make_trigger_create_handler,
    _make_update_handler as _make_trigger_update_handler,
)

if TYPE_CHECKING:
    from primer.api.registries.provider_registry import ProviderRegistry
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


CRUD_TOOLSET_ID = "crud"

CRUD_TOOL_NAMES: tuple[str, ...] = (
    "create_agent",
    "update_agent",
    "create_graph",
    "update_graph",
    "create_trigger",
    "update_trigger",
    "create_python_toolset",
    "update_python_toolset_source",
    "list_python_tools",
)

#: The crud tools that only read. No shipped gate parks them: the gates are for the builder's platform writes.
CRUD_READ_TOOL_NAMES: tuple[str, ...] = ("list_python_tools",)

#: The crud tools a fresh install gates: every one but the reads.
CRUD_GATED_TOOL_NAMES: tuple[str, ...] = tuple(name for name in CRUD_TOOL_NAMES if name not in CRUD_READ_TOOL_NAMES)


# Every other tool that makes one of these writes (all reachable through ``system__call_tool``), keyed ``(toolset_id,
# tool_name)``, with the crud tool that makes the same write (``None`` for a delete). ``bootstrap/seed.py`` gates each
# like the crud tools: gating those alone is not enough.
CRUD_TWINS: Mapping[tuple[str, str], str | None] = MappingProxyType({
    (SYSTEM_TOOLSET_ID, "create_agent"): "create_agent",
    (SYSTEM_TOOLSET_ID, "update_agent"): "update_agent",
    (SYSTEM_TOOLSET_ID, "delete_agent"): None,
    (SYSTEM_TOOLSET_ID, "create_graph"): "create_graph",
    (SYSTEM_TOOLSET_ID, "update_graph"): "update_graph",
    (SYSTEM_TOOLSET_ID, "delete_graph"): None,
    (TRIGGER_TOOLSET_ID, "create"): "create_trigger",
    (TRIGGER_TOOLSET_ID, "update"): "update_trigger",
    (TRIGGER_TOOLSET_ID, "delete"): None,
})

#: Every ``(toolset_id, tool_name)`` a fresh install gates: the crud writes, their twins and the admin-tier writes
#: (``admin_gates``). :func:`shipped_gate` says which gate each gets.
_BASE_DEFAULT_GATED_TOOLS: frozenset[tuple[str, str]] = frozenset((
    *((CRUD_TOOLSET_ID, name) for name in CRUD_GATED_TOOL_NAMES),
    *CRUD_TWINS,
    *ADMIN_GATES,
))
_GENERATED_DEFAULT_GATED_TOOLS: frozenset[tuple[str, str]] = frozenset()


class _DefaultGatedTools(Set[tuple[str, str]]):
    """Live immutable view of the single shipped-gate source."""

    @classmethod
    def _from_iterable(cls, values):
        return frozenset(values)

    def __contains__(self, value: object) -> bool:
        return value in _BASE_DEFAULT_GATED_TOOLS or value in _GENERATED_DEFAULT_GATED_TOOLS

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter(sorted(_BASE_DEFAULT_GATED_TOOLS | _GENERATED_DEFAULT_GATED_TOOLS))

    def __len__(self) -> int:
        return len(_BASE_DEFAULT_GATED_TOOLS | _GENERATED_DEFAULT_GATED_TOOLS)


DEFAULT_GATED_TOOLS: Set[tuple[str, str]] = _DefaultGatedTools()


def register_generated_default_gates(tool_ids: Set[tuple[str, str]]) -> None:
    """Add generated mutators to the same seed/default source as curated writes."""

    global _GENERATED_DEFAULT_GATED_TOOLS
    _GENERATED_DEFAULT_GATED_TOOLS |= frozenset(tool_ids)


def shipped_approvers(toolset_id: str, tool_name: str) -> ApproverSpec | None:
    """Who may decide the shipped gate of ``(toolset_id, tool_name)``: an admin only for ``admin_gates.ADMIN_GATES``
    (writes only an admin may make or that run code on the host), ``None`` (whoever may decide the session's gates)
    for every other tool.
    """
    if (toolset_id, tool_name) not in ADMIN_GATES:
        return None
    return ApproverSpec.model_validate(ADMIN_ONLY_SPEC)


def shipped_gate(toolset_id: str, tool_name: str) -> RequiredApprovalConfig | PolicyApprovalConfig | None:
    """The approval a fresh install gates ``(toolset_id, tool_name)`` with, a new copy each call (``required``, or a
    Rego policy), or ``None``.
    """
    if (toolset_id, tool_name) not in DEFAULT_GATED_TOOLS:
        return None
    gate = ADMIN_GATES.get((toolset_id, tool_name))
    return gate.model_copy(deep=True) if gate is not None else RequiredApprovalConfig()


# What each crud tool's approval card may show (the twins show the same, :func:`apply_twin_previews`). Paths name WHAT
# is created or changed; free text that can hold a pasted secret (prompts, descriptions, response_format, templates,
# arguments, webhook token and hmac_secret, toolset source) is deliberately not listed. "Show all" still returns the
# whole call to whoever may decide it.
_AGENT_PREVIEW = (
    "entity.id", "entity.model", "entity.temperature", "entity.max_tool_turns", "entity.max_output_tokens", "entity.tools",
    "entity.compaction_tool_access", "entity.allow_external_tools", "entity.use_workspace_instructions", "entity.tts_voice",
)
_GRAPH_PREVIEW = (
    "entity.id", "entity.nodes.kind", "entity.nodes.id", "entity.nodes.agent_id", "entity.nodes.graph_id", "entity.nodes.tool_id", "entity.nodes.profile_id",
    "entity.edges.kind", "entity.edges.from_node", "entity.edges.to_node", "entity.max_iterations", "entity.on_max_iterations",
)
_TRIGGER_CONFIG_PREVIEW = (
    "config.kind", "config.cron", "config.timezone", "config.catchup", "config.provider_id", "config.channel_id", "config.interactive", "config.fire_at",
    "config.wait_timeout_seconds",
)
PREVIEW_ARGS: dict[str, tuple[str, ...]] = {
    "create_agent": _AGENT_PREVIEW,
    "update_agent": ("id", *_AGENT_PREVIEW),
    "create_graph": _GRAPH_PREVIEW,
    "update_graph": ("id", *_GRAPH_PREVIEW),
    "create_trigger": ("slug", "name", "enabled", *_TRIGGER_CONFIG_PREVIEW),
    "update_trigger": ("id", "name", "enabled", *_TRIGGER_CONFIG_PREVIEW),
    "create_python_toolset": ("toolset_id", "default_timeout_seconds"),
    "update_python_toolset_source": ("toolset_id",),
    "list_python_tools": ("toolset_id",),
}


# A delete names the row it removes and nothing else.
_DELETE_PREVIEW = ("id",)


def twin_preview_args(toolset_id: str, tool_name: str) -> tuple[str, ...] | None:
    """What the approval card of a twin of a crud tool may show (:data:`CRUD_TWINS`): its crud sibling's paths (the arguments are the same), ``id`` for
    a delete. ``None`` for a tool that is not a twin."""
    if (toolset_id, tool_name) not in CRUD_TWINS:
        return None
    sibling = CRUD_TWINS[(toolset_id, tool_name)]
    return PREVIEW_ARGS[sibling] if sibling is not None else _DELETE_PREVIEW


def apply_twin_previews(toolset_id: str, registry: dict[str, tuple[Tool, ToolHandler]]) -> None:
    """Give each crud twin in ``registry`` (the tools of ``toolset_id``) the card its crud sibling shows.

    Raises ``ValueError`` for a preview path the twin's own schema lacks.
    """
    for (twin_toolset, bare), _sibling in CRUD_TWINS.items():
        if twin_toolset != toolset_id or bare not in registry:
            continue
        paths = twin_preview_args(twin_toolset, bare)
        tool, handler = registry[bare]
        gone = missing_paths(tool.args_schema, paths)
        if gone:
            raise ValueError(f"{toolset_id} tool {bare!r}: preview paths {gone} name no argument of its schema")
        registry[bare] = (tool.model_copy(update={"preview_args": paths}), handler)


def build_crud_toolset(
    *,
    storage_provider: "StorageProvider",
    claim_engine: Any = None,
    event_bus: Any = None,
    toolset_id: str = CRUD_TOOLSET_ID,
    provider_registry: "ProviderRegistry | None" = None,
    secret_provider: "SecretProvider | None" = None,
) -> InternalToolsetProvider:
    """Construct the immutable ``crud`` toolset.

    ``update_python_toolset_source`` evicts its cached adapter from ``provider_registry``
    (``None`` in standalone builds).
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {}
    async def _graph_pre_create(entity: Graph, *, person: Any = None) -> None:
        from primer.knowledge.checks import check_graph_id

        check_graph_id(entity)
        await check_graph_node_profiles(entity, storage_provider=storage_provider, person=person)

    async def _graph_pre_update(entity: Graph, existing: Graph, *, person: Any = None) -> None:
        await check_graph_node_profiles(entity, storage_provider=storage_provider, person=person, existing=existing)

    _graph_pre_create.takes_person = True  # type: ignore[attr-defined]
    _graph_pre_update.takes_person = True  # type: ignore[attr-defined]

    # The builder is the likeliest to name a profile or toolset that does not exist, so create and update run the
    # route's reference check; with the registry, a tool name its toolset does not list is refused too.
    pre_checks_by_label: dict[str, tuple[Any, Any]] = {
        "agent": agent_pre_checks(storage_provider, provider_registry),
        "graph": (_graph_pre_create, _graph_pre_update),
    }

    for label, plural, model_cls, guards in (
        ("agent", "agents", Agent, AGENT_GUARDS),
        ("graph", "graphs", Graph, GRAPH_GUARDS),
    ):
        pre_create, pre_update = pre_checks_by_label.get(label, (None, None))
        # The factory's default is NO guards, so they are passed here: a builder must not be able to create or delete a row
        # through a scope the system toolset's own guards do not cover.
        produced = _crud_tools_for(
            entity_label=label,
            entity_label_plural=plural,
            model_cls=model_cls,
            storage_provider=storage_provider,
            required_role="user",
            guards=guards,
            pre_create=pre_create,
            pre_update=pre_update,
            write_note=AGENT_WRITE_NOTE if label == "agent" else None,
            owned=True,
        )
        for bare in (f"create_{label}", f"update_{label}"):
            tool, handler = produced[bare]
            registry[bare] = (
                tool.model_copy(update={"toolset_id": toolset_id}),
                handler,
            )

    registry["create_trigger"] = (
        _TRIGGER_CREATE.model_copy(
            update={"id": "create_trigger", "toolset_id": toolset_id},
        ),
        _make_trigger_create_handler(storage_provider, claim_engine, event_bus, secret_provider),
    )
    registry["update_trigger"] = (
        _TRIGGER_UPDATE.model_copy(
            update={"id": "update_trigger", "toolset_id": toolset_id},
        ),
        _make_trigger_update_handler(storage_provider, claim_engine, event_bus, secret_provider),
    )

    registry.update(
        build_python_toolset_tools(
            storage_provider=storage_provider, toolset_id=toolset_id, provider_registry=provider_registry,
        )
    )

    for bare, paths in PREVIEW_ARGS.items():
        tool, handler = registry[bare]
        gone = missing_paths(tool.args_schema, paths)
        if gone:
            raise ValueError(f"crud tool {bare!r}: PREVIEW_ARGS {gone} name no argument of its schema")
        registry[bare] = (tool.model_copy(update={"preview_args": paths}), handler)

    logger.info(
        "crud toolset assembled with %d tools (id=%s)", len(registry), toolset_id,
    )
    return InternalToolsetProvider(toolset_id=toolset_id, registry=registry)


__all__ = [
    "CRUD_GATED_TOOL_NAMES",
    "CRUD_READ_TOOL_NAMES",
    "CRUD_TOOLSET_ID",
    "CRUD_TOOL_NAMES",
    "CRUD_TWINS",
    "DEFAULT_GATED_TOOLS",
    "PREVIEW_ARGS",
    "apply_twin_previews",
    "build_crud_toolset",
    "register_generated_default_gates",
    "shipped_approvers",
    "shipped_gate",
    "twin_preview_args",
]
