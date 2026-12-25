"""Abstract base class for toolset providers.

A *toolset* is the primer term for a source of tools the application can offer to LLMs. Implementations bind to a
configured provider at construction time and expose two operations: :meth:`ToolsetProvider.list_tools` (returned as
:class:`primer.model.chat.Tool` descriptors) and :meth:`ToolsetProvider.call` (returning a
:class:`primer.model.chat.ToolCallResult`).

The optional ``principal`` parameter on both methods is the identity in the dispatch or run context; the model cannot
choose it. ``None`` means the dispatch has no principal context. It never selects an MCP OAuth token: a browser
sign-in's token follows the acting person (:func:`primer.access.person.person_for_tool`), and a client-credentials token
is shared by every caller.

An MCP adapter with no usable sign-in for the call raises :class:`primer.model.mcp_oauth.McpSignInRequiredError`. Agent
dispatch turns that into a tool error, while remote listing omits the toolset and adds a notice to the turn.

The sign-ins (the service, the routes, the refresh lease and the status) are described in
``docs/dev/subsystems/mcp-oauth.md``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, ClassVar

from primer.model.chat import Tool, ToolCallResult

if TYPE_CHECKING:
    from primer.model.yield_ import ToolContext


class ToolsetProvider(ABC):
    """Provider-agnostic interface to a source of tools.

    Sibling of :class:`primer.int.LLM` and :class:`primer.int.Embedder`.
    Subclasses are bound to one configured toolset; ``list_tools`` /
    ``call`` are the only operations.
    """

    #: ``True`` for a provider whose :meth:`list_tools` goes over a network or starts a process, so it can fail, or
    #: never answer, for reasons outside this process (an MCP server). A turn lists such a toolset bounded and leaves it
    #: out of the turn when it cannot list (:mod:`primer.agent.tool_listing`); a provider that lists in-process leaves
    #: this ``False``, and a failure to list stays the turn's failure.
    lists_remotely: ClassVar[bool] = False

    #: ``True`` for a toolset that comes from outside (an MCP server, python code). Its calls reach neither the
    #: workspace nor the platform through this process's built-in tools, so inside a round of tool jobs each such
    #: toolset has a lane of its own.
    outside: ClassVar[bool] = False

    @abstractmethod
    def list_tools(
        self,
        *,
        principal: str | None = None,
    ) -> AsyncIterator[Tool]:
        """Yield every tool this provider exposes.

        Concrete implementations are async generators. ``principal`` is the identity supplied by the dispatch or run
        context; MCP OAuth credentials ignore it (they follow the acting person); ``None`` means no principal context.

        Each returned descriptor's :attr:`Tool.toolset_id` MUST match the provider's configured toolset id so callers
        can route tool-call invocations back to the right provider.

        Raises :class:`primer.model.mcp_oauth.McpSignInRequiredError` when the MCP toolset has no usable sign-in for the
        person the dispatch acts for; :class:`primer.model.except_.ProviderError` /
        :class:`primer.model.except_.NetworkError` for standard upstream / transport failures.
        """

    @abstractmethod
    async def call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: str | None = None,
        ctx: "ToolContext | None" = None,
    ) -> ToolCallResult:
        """Invoke a tool by name and return its result.

        ``tool_name`` is the wire name of the tool (each :class:`Tool`'s ``id``). ``arguments`` is the pre-parsed
        argument object; the caller parses the model's ``ToolCallPart`` arguments before dispatch.

        ``ctx`` is an optional :class:`primer.model.yield_.ToolContext` for yielding tools; providers MUST tolerate
        ``ctx=None`` and only inject when both the handler declares it and the caller supplied one.

        Returns a :class:`ToolCallResult`; ``is_error=True`` indicates a tool-level failure that should be reported back
        to the model on the next turn (rather than aborted).

        Raises :class:`primer.model.except_.UnsupportedContentError` when ``tool_name`` is not exposed by this provider,
        :class:`primer.model.mcp_oauth.McpSignInRequiredError` when the MCP toolset has no usable sign-in, and
        :class:`primer.model.yield_.YieldToWorker` when the tool yielded - its turn is paused until the named event
        fires; the caller propagates this up to the worker pool which writes the parked-state blob and releases the
        lease.
        """

    def is_yielding(self, tool_name: str) -> bool:
        """Return True if this tool yields control (raises :class:`YieldToWorker`).

        Used by the MCP server endpoint to filter out tools it cannot round-trip - MCP has no park/resume protocol in
        v1, so yielding tools cannot be exposed.

        Default: ``False``. The ``tool_name`` is the bare wire name (matches :attr:`Tool.id`), NOT the
        ``toolset_id__name`` scoped form.
        """
        del tool_name
        return False

    def requires_workspace(self, tool_name: str) -> bool:
        """Return True if this tool requires a live workspace.

        Such tools read ``ctx.workspace_id`` for file I/O and only make sense inside a workspace session. Consulted by
        the chat suppression choke point (:meth:`ToolExecutionManager.list_tools`) to drop them from chat tool context,
        and by the MCP exposure guard (:func:`primer.mcp.safety.is_exposable`) to keep them off the stateless MCP
        surface.

        Default: ``False``. Providers whose handlers read ``ctx.workspace_id`` override this.
        """
        del tool_name
        return False

    def required_role(self, tool_name: str) -> str:
        """RBAC role required to invoke ``tool_name`` over MCP.

        Consulted by :func:`primer.mcp.dispatch.invoke_exposed` for *every* exposed tool (not just reserved ``system``
        mutations) so the declared role is the single source of truth for the gate.

        Default: ``"admin"`` (fail-closed) for providers that don't maintain their own per-tool role registry.
        :class:`primer.toolset.internal.InternalToolsetProvider` overrides this to read the role declared on the
        :class:`Tool`.
        """
        del tool_name
        return "admin"

    async def aclose(self) -> None:
        """Release backend resources held by this provider. Default no-op."""
        return
