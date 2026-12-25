"""Abstract base class for toolset providers: a source of tools the application can offer to LLMs.

The optional ``principal`` on both methods is the identity in the dispatch or run context; the model cannot choose it.
It never selects an MCP OAuth token: a browser sign-in's token follows the acting person, and a client-credentials token
is shared by every caller. A missing sign-in raises :class:`primer.model.mcp_oauth.McpSignInRequiredError` (see
``docs/dev/subsystems/mcp-oauth.md``).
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
        """Invoke a tool by name and return its result; ``is_error=True`` is a tool-level failure the model is told
        about.

        ``tool_name`` is the :class:`Tool`'s ``id``; ``arguments`` is the already parsed object. Providers MUST tolerate
        ``ctx=None`` and inject it only into a handler that declares it.

        Raises :class:`primer.model.except_.UnsupportedContentError` for a name this provider does not expose,
        :class:`primer.model.mcp_oauth.McpSignInRequiredError` for a missing sign-in, and
        :class:`primer.model.yield_.YieldToWorker` when the tool yielded, which the caller passes up to the worker pool.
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
