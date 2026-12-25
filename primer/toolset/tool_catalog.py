"""One catalog of every tool an agent can call: the built-in toolsets, the session file tools and the client tool.

The session and client tools are called by scoped id, not through ``call_tool`` (:data:`DIRECT_CALL_TOOLSETS`). ``crud``
is imported only inside :func:`default_gate`: ``_system_crud`` builds ``describe_tool`` on this module.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from primer.agent.tool_schemas import LIST_TIMEOUT_S, WORKSPACE_TOOL_ARGS, WORKSPACE_TOOLSET
from primer.int.toolset import ToolsetProvider
from primer.model.chat import Tool
from primer.model.except_ import AuthRequiredError, NotFoundError, PrimerError, ProviderError
from primer.toolset.client import CLIENT_TOOLSET_ID, ClientToolsetProvider
from primer.workspace.local import tools as _local_tools

if TYPE_CHECKING:
    from primer.api.registries.provider_registry import ProviderRegistry

logger = logging.getLogger(__name__)

#: The scope of the seven session file tools (the tool manager's ``WORKSPACE_TOOLSET_ID``).
SESSION_TOOLSET_ID = WORKSPACE_TOOLSET
#: The scope of the console's client tool.
CLIENT_SCOPE_ID = CLIENT_TOOLSET_ID
#: The scopes whose tools are called by their scoped id, and are NOT reachable through ``call_tool``.
DIRECT_CALL_TOOLSETS = frozenset({SESSION_TOOLSET_ID, CLIENT_SCOPE_ID})

# The session tools are available to any authenticated user rank: the run is already inside a session the caller has open.
_USER_ROLE = "user"

# The local classes carry each tool's description, examples and Stop declaration; the argument models are the table the policy checks already use.
_SESSION_TOOL_CLASSES = (
    _local_tools.Edit, _local_tools.Exec, _local_tools.Glob, _local_tools.Grep, _local_tools.Ls, _local_tools.Read, _local_tools.Write,
)


@dataclass(frozen=True)
class ToolEntry:
    """One agent-callable tool plus what its descriptor does not say; ``tool.id`` is the bare ``tool_name`` of a
    ``call_tool``, ``default_gate`` the gate that SHIPS on it (:func:`default_gate`).
    """

    toolset_id: str
    tool: Tool
    required_role: str
    pauses_turn: bool
    needs_workspace: bool
    default_gate: str | None

    @property
    def scoped_id(self) -> str:
        """``<toolset>__<tool>``, the name a model calls a direct tool by and the key the catalog is sorted on."""
        return f"{self.toolset_id}__{self.tool.id}"

    @property
    def via_call_tool(self) -> bool:
        """True when ``system__call_tool`` runs this tool; False for the session file tools and the client tool, which are called directly."""
        return self.toolset_id not in DIRECT_CALL_TOOLSETS


def session_tool_descriptors() -> list[Tool]:
    """The seven session file tools, sorted by id, described through the lookup the tool manager uses
    (``resolve_description``), so the catalog and the model read one description.
    """
    from primer.toolset.tool_docs import resolve_description

    out: list[Tool] = []
    for cls in sorted(_SESSION_TOOL_CLASSES, key=lambda c: c.id):
        args_schema = WORKSPACE_TOOL_ARGS[cls.id].model_json_schema()
        description, examples = resolve_description(
            toolset_id=SESSION_TOOLSET_ID,
            tool_id=cls.id,
            fallback_description=cls.description,
            fallback_examples=cls.examples,
            args_schema=args_schema,
            scoped_id=f"{SESSION_TOOLSET_ID}__{cls.id}",
        )
        out.append(
            Tool(
                id=cls.id,
                toolset_id=SESSION_TOOLSET_ID,
                description=description,
                args_schema=args_schema,
                examples=examples,
                requires_workspace=True,
                required_role=_USER_ROLE,
                interruptible=cls.interruptible,
                preview_args=cls.preview_args,
            )
        )
    return out


async def client_tool_descriptors() -> list[Tool]:
    """The client toolset's tools (the console actions an agent may trigger), as its provider lists them."""
    return [tool async for tool in ClientToolsetProvider().list_tools()]


def default_gate(toolset_id: str, tool_name: str) -> str | None:
    """The gate that SHIPS on a tool (``"required"`` or ``"policy"``, a Rego condition), or ``None``.

    Every shipped row is seeded disabled, and an operator can enable, retune or add gates: this is what a fresh install
    stores, and the live answer is the ``ApprovalResolver``'s (``system__describe_tool``).
    """
    from primer.toolset.crud import shipped_gate

    gate = shipped_gate(toolset_id, tool_name)
    return gate.type.value if gate is not None else None


def _entry(provider: ToolsetProvider, toolset_id: str, tool: Tool) -> ToolEntry:
    """One entry, with the role and the pause read the way ``call_tool`` and the tool manager read them (the provider's answer, else the descriptor's flag)."""
    return ToolEntry(
        toolset_id=toolset_id,
        tool=tool,
        required_role=provider.required_role(tool.id),
        pauses_turn=bool(provider.is_yielding(tool.id) or tool.yields),
        needs_workspace=bool(tool.requires_workspace),
        default_gate=default_gate(toolset_id, tool.id),
    )


def _session_entries() -> list[ToolEntry]:
    return [
        ToolEntry(
            toolset_id=SESSION_TOOLSET_ID,
            tool=tool,
            required_role=_USER_ROLE,
            pauses_turn=False,
            needs_workspace=bool(tool.requires_workspace),
            default_gate=default_gate(SESSION_TOOLSET_ID, tool.id),
        )
        for tool in session_tool_descriptors()
    ]


async def _client_entries() -> list[ToolEntry]:
    provider = ClientToolsetProvider()
    return [_entry(provider, CLIENT_SCOPE_ID, tool) async for tool in provider.list_tools()]


async def collect_tool_entries(toolset_providers: Mapping[str, ToolsetProvider]) -> list[ToolEntry]:
    """Every tool of every provider, plus the session and client tools, sorted by scoped id.

    A provider whose ``list_tools`` raises is skipped whole with a WARNING: a half listing would drop tools from the
    next build, and one broken toolset must not hide the others.
    """
    entries: list[ToolEntry] = []
    for toolset_id, provider in toolset_providers.items():
        try:
            listed = [_entry(provider, toolset_id, tool) async for tool in provider.list_tools(principal=None)]
        except Exception as exc:  # noqa: BLE001 - a toolset that cannot list is skipped, not fatal
            logger.warning("tool catalog: toolset %r could not list its tools and is left out: %s: %s", toolset_id, type(exc).__name__, exc)
            continue
        entries.extend(listed)
    entries.extend(_session_entries())
    entries.extend(await _client_entries())
    return sorted(entries, key=lambda entry: entry.scoped_id)


async def list_toolset_entries(
    provider_registry: "ProviderRegistry", toolset_id: str, *, principal: str | None = None,
) -> list[ToolEntry]:
    """Every tool of ONE toolset, for a run in flight; other than session and client, listed under ``LIST_TIMEOUT_S``.

    ``NotFoundError`` means an unknown toolset only; a listing that times out or fails is ``ProviderError``, and
    ``AuthRequiredError`` propagates (its consent URL is for the person, so it is not "no such tool"). ``principal`` is
    the run's own, for a toolset with per-user state.
    """
    if toolset_id == SESSION_TOOLSET_ID:
        return _session_entries()
    if toolset_id == CLIENT_SCOPE_ID:
        return await _client_entries()
    provider = await provider_registry.get_toolset(toolset_id)
    try:
        async with asyncio.timeout(LIST_TIMEOUT_S):
            return [_entry(provider, tool.toolset_id or toolset_id, tool) async for tool in provider.list_tools(principal=principal)]
    except NotFoundError as exc:
        raise ProviderError(f"toolset {toolset_id!r} could not list its tools: {exc.message}", cause=exc) from exc
    except PrimerError:
        raise
    except TimeoutError as exc:
        raise ProviderError(f"toolset {toolset_id!r} did not list its tools within {LIST_TIMEOUT_S:g} seconds", cause=exc) from exc
    except Exception as exc:  # noqa: BLE001 - an adapter that fails with a bare exception is a provider failure to the caller
        raise ProviderError(f"toolset {toolset_id!r} could not list its tools: {type(exc).__name__}: {exc}", cause=exc) from exc


async def find_tool_entry(
    provider_registry: "ProviderRegistry", toolset_id: str, tool_name: str, *, principal: str | None = None,
) -> ToolEntry | None:
    """The entry of ``tool_name`` in ``toolset_id``, or ``None`` (unknown, or a listing that fails, logged);
    ``AuthRequiredError`` propagates.
    """
    try:
        entries = await list_toolset_entries(provider_registry, toolset_id, principal=principal)
    except AuthRequiredError:
        raise
    except NotFoundError:
        return None
    except PrimerError as exc:
        logger.warning("tool catalog: toolset %r could not be listed for %r: %s: %s", toolset_id, tool_name, type(exc).__name__, exc)
        return None
    return next((entry for entry in entries if entry.tool.id == tool_name), None)


def _first_sentence(text: str) -> str:
    """The first sentence of a rendered description: up to the first period followed by a space or a line break."""
    text = (text or "").strip()
    for i, char in enumerate(text):
        if char == "." and i + 1 < len(text) and text[i + 1] in " \n":
            return text[: i + 1].strip()
    return text


def _query_words(query: str) -> list[str]:
    """The query's words: lower-cased, split on anything that is not a letter or digit."""
    return [word for word in re.split(r"[^0-9a-z]+", query.lower()) if word]


def _score_entry(entry: ToolEntry, words: list[str]) -> int:
    """One entry's score for the query words (zero drops it): a word in the call name's ``_`` parts scores 3, in the
    description 1, once per field; a word over three letters is also tried without its trailing ``s``.
    """
    name_parts = frozenset(part for part in entry.scoped_id.lower().split("_") if part)
    description_words = frozenset(_query_words(entry.tool.description or ""))
    score = 0
    for word in words:
        forms = {word}
        if len(word) > 3 and word.endswith("s"):
            forms.add(word[:-1])
        if forms & name_parts:
            score += 3
        if forms & description_words:
            score += 1
    return score


async def search_tool_entries(
    provider_registry: "ProviderRegistry",
    query: str,
) -> list[ToolEntry]:
    """The entries scoring above zero for the query, best first, ties by call name (``system__search_tools``).

    The catalogue is the built-in toolsets the install keeps on plus the session and client
    scopes, as the wiki documents.
    """
    from primer.bootstrap.seed import builtin_toolset_providers

    providers = await builtin_toolset_providers(provider_registry)
    entries = await collect_tool_entries(providers)
    words = _query_words(query)
    scored: list[tuple[int, ToolEntry]] = []
    for entry in entries:
        score = _score_entry(entry, words)
        if score:
            scored.append((score, entry))
    scored.sort(key=lambda pair: (-pair[0], pair[1].scoped_id))
    return [entry for _, entry in scored]


def search_tool_document(entry: ToolEntry) -> dict[str, Any]:
    """One ``search_tools`` result row; the keys are a contract. Every tool is listed whatever the caller's role:
    ``call_tool`` refuses one above the run's role.
    """
    return {
        "tool": entry.scoped_id,
        "summary": _first_sentence(entry.tool.description or ""),
        "required_role": entry.required_role,
        "pauses_turn": entry.pauses_turn,
        "needs_workspace": entry.needs_workspace,
    }


__all__ = [
    "CLIENT_SCOPE_ID",
    "DIRECT_CALL_TOOLSETS",
    "SESSION_TOOLSET_ID",
    "ToolEntry",
    "client_tool_descriptors",
    "collect_tool_entries",
    "default_gate",
    "find_tool_entry",
    "list_toolset_entries",
    "search_tool_document",
    "search_tool_entries",
    "session_tool_descriptors",
]
