"""In-process tool source over a static registry of ``Tool`` descriptors and async handlers: no
server, no transport, no auth.

A handler may return :class:`Yielded` to park the turn; it must then declare ``ctx: ToolContext``, which only
handlers that name it receive.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Union

from primer.int.toolset import ToolsetProvider
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import ConfigError, UnsupportedContentError
from primer.model.yield_ import ToolContext, YieldToWorker, Yielded


logger = logging.getLogger(__name__)


# A handler takes ``(arguments)``, or ``(arguments, ctx=ToolContext)`` to yield; the provider reads
# the signature to choose.
ToolHandler = Callable[..., Awaitable[ToolCallResult | Yielded]]
"""Async function that executes one tool call.

Receives the parsed argument dict and (optionally) a
:class:`ToolContext`. Returns a :class:`ToolCallResult` for normal
tools or a :class:`Yielded` sentinel for yielding tools (the
provider re-raises the sentinel as :class:`YieldToWorker`).

The handler may raise; the provider does not catch — exceptions
propagate to the caller of :meth:`InternalToolsetProvider.call`.
"""


class InternalToolsetProvider(ToolsetProvider):
    """In-process :class:`ToolsetProvider` over a static registry."""

    def __init__(
        self,
        toolset_id: str,
        registry: dict[str, tuple[Tool, ToolHandler]],
    ) -> None:
        self._toolset_id = toolset_id
        # Defensive copy -- caller mutations after construction must not
        # alter the provider's view.
        self._registry: dict[str, tuple[Tool, ToolHandler]] = dict(registry)
        # Which handlers take ``ctx``, computed once so dispatch pays no introspection per call.
        self._handler_takes_ctx: dict[str, bool] = {}
        # From ``make_tool``'s ``yields`` and ``requires_workspace``; the MCP endpoint filters the
        # tools it exposes on them.
        self._yielding_names: set[str] = set()
        self._workspace_names: set[str] = set()
        self._required_roles: dict[str, str] = {}
        for name, (tool, handler) in self._registry.items():
            if tool.toolset_id != toolset_id:
                raise ConfigError(
                    f"Tool {name!r} declares toolset_id={tool.toolset_id!r} "
                    f"but provider toolset_id={toolset_id!r}"
                )
            self._handler_takes_ctx[name] = _handler_takes_ctx(handler)
            if tool.yields:
                self._yielding_names.add(name)
            if tool.requires_workspace:
                self._workspace_names.add(name)
            if tool.required_role is not None:
                self._required_roles[name] = tool.required_role

    def is_yielding(self, tool_name: str) -> bool:
        """Whether ``tool_name`` can park the turn (its ``yields`` flag); unknown names are ``False``."""
        return tool_name in self._yielding_names

    def requires_workspace(self, tool_name: str) -> bool:
        """Whether ``tool_name`` needs a live workspace; unknown names are ``False``."""
        return tool_name in self._workspace_names

    def required_role(self, tool_name: str) -> str:
        """The role needed to call ``tool_name`` over MCP. Fail closed: an undeclared or unknown
        tool needs ``admin``.
        """
        return self._required_roles.get(tool_name, "admin")

    async def list_tools(
        self,
        *,
        principal: str | None = None,
    ) -> AsyncIterator[Tool]:
        del principal  # explicitly ignored -- internal registry has no per-user state
        for _, (tool, _) in self._registry.items():
            yield tool

    async def call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: str | None = None,
        ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        """Dispatch ``tool_name``; ``ctx`` goes only to a handler that declares it.

        A :class:`Yielded` result is stamped with the registered name, so resume needs no message history, and raised as
        :class:`YieldToWorker`. Raises :class:`UnsupportedContentError` for an unknown name.
        """
        del principal  # explicitly ignored
        entry = self._registry.get(tool_name)
        if entry is None:
            raise UnsupportedContentError(
                f"tool {tool_name!r} not in toolset {self._toolset_id!r}"
            )
        _, handler = entry
        logger.debug(
            "InternalToolsetProvider dispatching %r in toolset %r",
            tool_name,
            self._toolset_id,
        )
        if self._handler_takes_ctx.get(tool_name) and ctx is not None:
            result = await handler(arguments, ctx=ctx)
        else:
            result = await handler(arguments)

        if isinstance(result, Yielded):
            stamped = Yielded(
                tool_name=tool_name,
                event_key=result.event_key,
                timeout=result.timeout,
                resume_metadata=result.resume_metadata,
            )
            # No ``ctx`` means no tool_call_id to key the event on: a programming bug, so fail loud.
            if ctx is None:
                raise ConfigError(
                    f"tool {tool_name!r} returned Yielded but its "
                    f"handler doesn't accept ToolContext — yielding "
                    f"handlers must declare `ctx: ToolContext`"
                )
            raise YieldToWorker(stamped, tool_call_id=ctx.tool_call_id)
        return result


def _handler_takes_ctx(handler: ToolHandler) -> bool:
    """Whether the handler's signature names a ``ctx`` parameter."""
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        # Some C-backed callables expose no signature: treat them as taking no ctx.
        return False
    return "ctx" in sig.parameters
