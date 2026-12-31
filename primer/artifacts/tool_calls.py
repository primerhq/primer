"""One tool, called by a page as its viewer and without a session.

It goes through ``call_tool``, the tool with which an agent calls another one: that one checks the access, the role, what no page may do and
whether the call needs approval, and fills in secrets. What it cannot do without a session, :func:`runs_alone` tells beforehand.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from primer.access.acting import acting_as
from primer.access.person import direct_actor, person_from_ref
from primer.access.tools import toolset_use
from primer.agent import tool_listing
from primer.agent.inner_dispatch import dispatch_inner_tool
from primer.agent.tool_manager import WORKSPACE_EXT_TOOLSET_ID, WORKSPACE_TOOLSET_ID
from primer.common.toolset_ids import canonical_toolset_id
from primer.model.chat import ToolCallResult
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.yield_ import ToolContext, YieldToWorker

if TYPE_CHECKING:
    from primer.api.registries.provider_registry import ProviderRegistry
    from primer.model.principal import PrincipalRef

#: Runs whatever tool it is told to, which its name does not tell the viewer. A page names the tool itself.
CALL_TOOL = "system__call_tool"


def _split(tool: str) -> tuple[str, str]:
    toolset, _, name = tool.rpartition("__")
    return canonical_toolset_id(toolset), name


def _context(caller: PrincipalRef) -> ToolContext:
    return ToolContext(
        tool_call_id=f"page-{uuid.uuid4().hex}", session_id=None, workspace_id=None, initiated_by=caller, actor=direct_actor(caller),
    )


async def runs_alone(registry: ProviderRegistry, caller: PrincipalRef, tool: str) -> bool:
    """Whether the tool can run without a session: it needs no workspace and waits for nothing, as its toolset lists it. One the caller
    may not use or that is not there counts as such, because the call itself says so. Of a toolset that does not answer nothing is run:
    what it starts could be running still when the page is told that it failed, and tries again.
    """
    toolset_id, name = _split(tool)
    if toolset_id in (WORKSPACE_TOOLSET_ID, WORKSPACE_EXT_TOOLSET_ID):
        return False
    person = person_from_ref(caller)
    usable = (await toolset_use(registry.storage_provider, person, [toolset_id]))[toolset_id]
    if usable is not None and name not in usable:
        return True
    try:
        provider = await registry.get_toolset(toolset_id)
    except NotFoundError:
        return True
    with acting_as(person):
        listing = await tool_listing.list_remote_toolset(
            provider, principal=_context(caller).principal, timeout_s=tool_listing.TURN_TOOLSET_LIST_TIMEOUT_S,
        )
    if listing.reason is not None:
        raise ConflictError(f"The toolset {toolset_id!r} cannot be used right now: {listing.state}.")
    return not any(t.id == name and (t.yields or t.requires_workspace) for t in listing.tools)


def _cannot_wait() -> ConflictError:
    return ConflictError("This tool has to wait, which it can only do in a session, and its toolset did not say so.")


async def call(registry: ProviderRegistry, caller: PrincipalRef, tool: str, arguments: dict[str, Any]) -> ToolCallResult | dict[str, Any]:
    """What the tool answers, or the approval it needs first, as a session's wait would hold it."""
    system, name = _split(CALL_TOOL)
    provider = await registry.get_toolset(system)
    try:
        return await provider.call(tool_name=name, arguments={"tool": tool, "arguments": arguments}, ctx=_context(caller))
    except YieldToWorker as waits:
        if waits.yielded.tool_name != "_approval":
            raise _cannot_wait() from waits
        return waits.yielded.resume_metadata


async def call_approved(
    registry: ProviderRegistry, caller: PrincipalRef, *, toolset_id: str, tool_name: str, arguments: dict[str, Any],
) -> ToolCallResult:
    """The call once it was approved. Whether the caller may use the tool is asked again; whether it needs approval is not."""
    try:
        return await dispatch_inner_tool(
            provider=await registry.get_toolset(toolset_id), toolset_id=toolset_id, tool_name=tool_name, arguments=arguments,
            ctx=_context(caller), storage_provider=registry.storage_provider, secret_provider=registry.secret_provider,
        )
    except YieldToWorker as waits:
        raise _cannot_wait() from waits


__all__ = ["CALL_TOOL", "call", "call_approved", "runs_alone"]
