"""The calls that the code of a Python tool makes to primer.

Each goes through ``system__call_tool`` as the person the tool runs for, so access, approvals and secrets are decided
where they are for an agent. Nothing here can wait: a process holds its place meanwhile.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from primer.access.person import direct_actor
from primer.agent.call_scope import current_call_scope, current_interrupt
from primer.artifacts.never import never_route, never_tool
from primer.common.toolset_ids import canonical_toolset_id
from primer.events.recorder import recorder_for
from primer.model.chat import ToolCallResult
from primer.model.except_ import AuthRequiredError
from primer.model.yield_ import ToolContext, YieldCancelled, YieldToWorker, asks_a_person
from primer.toolset.python_runner.runners import refusal

logger = logging.getLogger(__name__)

#: How many calls from code may stand inside each other: a tool runs an agent that uses a tool that runs an agent. Each
#: holds one process.
MAX_NESTED = 5

#: What the message of an error does not repeat from the body a tool or a route answered with.
_PLAIN = frozenset({"type", "message", "title", "status", "detail", "instance"})

_nested: ContextVar[int] = ContextVar("primer_python_tool_nested", default=0)


async def call_primer(
    registry: Any, ctx: ToolContext | None, via: str, tool: str, arguments: dict[str, Any],
) -> dict[str, Any]:
    """Run ``tool`` for the code of the Python tool ``via``, which was called with ``ctx``."""
    inner = replace(ctx or _in_no_session(), can_wait=False)
    depth = _nested.set(_nested.get() + 1)
    try:
        answer = _out_of_reach(tool) or await _call(registry, inner, tool, arguments)
    finally:
        _nested.reset(depth)
    await recorder_for(registry.storage_provider).emit(
        "tool.called", session_id=inner.session_id, workspace_id=inner.workspace_id,
        payload={"tool": tool, "ok": answer["ok"], "via": via},
    )
    # A tool can swallow the cancel of a Stop (the start of an MCP server does): the code must not go on then.
    stop, scope = current_interrupt(), current_call_scope()
    if (stop is not None and stop.is_set()) or (scope is not None and scope.abandoned):
        raise asyncio.CancelledError("stopped by user")
    return answer


def _in_no_session() -> ToolContext:
    """The context of a call over MCP, which has none: the person is the one who asked."""
    from primer.mcp.server import current_actor  # lazy, both: heavy, and only this path needs them
    from primer.toolset.trigger import _caller

    return ToolContext(
        tool_call_id=f"code-{uuid.uuid4().hex}", session_id=None, workspace_id=None,
        initiated_by=_caller(None), actor=direct_actor(current_actor.get()),
    )


def _out_of_reach(tool: str) -> dict[str, Any] | None:
    """The refusal of what code never does, whoever it runs for: the list of what a page never does."""
    from primer.api.route_tools import generated_route_tool  # lazy: the API imports the toolsets

    head, _, name = tool.rpartition("__")
    toolset_id = canonical_toolset_id(head)
    if (toolset_id, name) == ("system", "call_tool"):
        return refusal("forbidden", "name the tool itself instead of system__call_tool")
    route = generated_route_tool(toolset_id, name)
    if never_tool(toolset_id, name) or (route is not None and never_route(route.method, route.path, route.tags)):
        return refusal("forbidden", f"{tool} is never used by the code of a tool")
    if _nested.get() > MAX_NESTED:
        return refusal("too-deep", f"{MAX_NESTED} calls from the code of tools already wait for each other")
    return None


async def _call(registry: Any, ctx: ToolContext, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        system = await registry.get_toolset("system")
        result = await system.call(tool_name="call_tool", arguments={"tool": tool, "arguments": arguments}, ctx=ctx)
    except YieldToWorker as park:
        return await _let_go(registry, ctx, tool, park)
    except AuthRequiredError:
        return refusal("sign-in-required", f"{tool} needs a sign-in first: open its toolset in the console")
    except Exception as exc:  # noqa: BLE001 - whatever it is, the code gets it as an error and decides
        logger.warning("python tool: the call of %s failed", tool, exc_info=True)
        return refusal("tool-error", str(exc) or type(exc).__name__)
    if not result.is_error:
        return {"ok": True, "text": result.output}
    try:
        problem = json.loads(result.output)
        # A tool answers ``type`` and ``message``, a route ``/errors/<type>`` and ``detail``.
        kind, message = str(problem["type"]).rpartition("/")[2], str(problem.get("message") or problem["detail"])
        more = {key: value for key, value in problem.items() if key not in _PLAIN and value}
    except (ValueError, KeyError, TypeError, AttributeError):
        return refusal("tool-error", result.output)
    return refusal(kind, f"{message} {json.dumps(more)}" if more else message)


async def _let_go(registry: Any, ctx: ToolContext, tool: str, park: YieldToWorker) -> dict[str, Any]:
    """End what the tool (an agent it ran) waits for, as a cancel of the wait does, and say what that was."""
    from primer.toolset.python_runner.provider import python_tool_resume  # lazy: it imports this module
    from primer.worker.yield_resume_registry import ResumeContext, get_resume_hook, has_resume_hook

    waiting, about = park.yielded, park.yielded.resume_metadata or {}
    hook = get_resume_hook(waiting.tool_name) if has_resume_hook(waiting.tool_name) else None
    # The hook of a Python tool is its author's code, and such a wait leaves nothing behind.
    if hook is not None and hook is not python_tool_resume:
        gone = YieldCancelled(reason="the code of a tool cannot wait", cancelled_at=datetime.now(UTC), elapsed_seconds=0.0)
        try:
            cleared = hook(about, gone, ResumeContext(
                tool_name=waiting.tool_name, tool_call_id=park.tool_call_id, session_id=ctx.session_id,
                resolve_provider=registry.get_toolset,
            ))
            if not isinstance(cleared, ToolCallResult):
                await cleared
        except Exception:  # noqa: BLE001 - what stays is collected later; the code still gets its answer
            logger.warning("python tool: what %s waited for was not cleared", waiting.tool_name, exc_info=True)
    question = about.get("prompt") or (about.get("params") or {}).get("question")
    if question:
        what = f"asked a person: {question}"
    elif waiting.tool_name == "_approval":
        what = f"needs an approval for {about['original_call']['name']}"
    else:
        what = f"waited for {waiting.tool_name}"
    return refusal(
        "needs-a-person" if asks_a_person(waiting) else "cannot-wait",
        f"{tool} {what}. The code of a tool cannot wait, so this ended there; what it did before stays done",
    )


__all__ = ["MAX_NESTED", "call_primer"]
