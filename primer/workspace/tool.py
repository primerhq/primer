"""The envelope of workspace tools: :class:`WorkspaceTool`, :class:`ToolCallContext` and :class:`ToolResult`.

The runtime validates the arguments and truncates the output around ``execute()``.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field


if TYPE_CHECKING:
    from primer.model.chat import ToolExample
    from primer.workspace.session import AgentSession


class ToolResult(BaseModel):
    """What a workspace tool returns from its ``execute()`` call.

    The agent runtime applies outer truncation to ``output`` unless the
    tool already truncated -- see the spec's "Tool dispatch wrapping"
    section. Tools that page their own output (e.g. ``read`` with
    ``limit``) opt out of outer truncation by setting
    ``truncated=True`` and supplying ``output_path``.
    """

    output: str = Field(
        ...,
        description="The string the LLM sees as the tool result.",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Per-tool extras for the runtime / UI. Not always shown to "
            "the model; intended for telemetry, attachments, etc."
        ),
    )
    truncated: bool = Field(
        default=False,
        description=(
            "True if the tool already truncated its own output and "
            "the runtime should NOT apply outer truncation. When True, "
            "``output_path`` SHOULD be set."
        ),
    )
    output_path: str | None = Field(
        default=None,
        description=(
            "When truncated, absolute path to the cached full output "
            "under ``.tmp/<session_id>/``. ``None`` when not truncated."
        ),
    )


class ToolCallContext(BaseModel):
    """What the runtime hands a tool's ``execute()``.

    Carries the workspace / session / agent / call identifiers so the
    tool can attribute its writes to the right state slot, plus the
    cooperative cancel signal and the live :class:`AgentSession` handle
    (so tools that need to cache large output or commit additional
    state can do so directly).

    The two callback fields (``metadata_callback``, ``ask_callback``)
    are optional; the runtime supplies them when the tool needs to
    push mid-execution UI updates or request permission decisions.
    The permission-request / decision protocol is not yet designed
    (see spec rev 3 -- approvals are a future concern); for now
    ``ask_callback`` is typed as ``Callable[[Any], Awaitable[Any]]``
    and will be tightened once the protocol lands.
    """

    workspace_id: str = Field(..., min_length=1)
    session_id: str = Field(..., min_length=1)
    agent_id: str = Field(..., min_length=1)
    call_id: str = Field(
        ...,
        min_length=1,
        description="The model-supplied tool call id.",
    )
    abort: asyncio.Event = Field(
        ...,
        exclude=True,
        description=(
            "Cooperative cancellation signal. Tools SHOULD check it at "
            "convenient yield points and exit promptly when set."
        ),
    )
    session: "AgentSession" = Field(
        ...,
        exclude=True,
        description=(
            "Live :class:`AgentSession` handle. Tools that need to "
            "cache large output or commit additional state call into "
            "the session directly."
        ),
    )
    metadata_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = Field(
        default=None,
        exclude=True,
        description=(
            "Optional callback for pushing mid-execution metadata "
            "updates to the runtime / UI."
        ),
    )
    # The approval request and decision shapes are not decided yet: tighten from Any when they are.
    ask_callback: Callable[[Any], Awaitable[Any]] | None = Field(
        default=None,
        exclude=True,
        description=(
            "Optional callback for requesting a permission decision "
            "from the user. Request / response shapes TBD when the "
            "approval protocol is designed."
        ),
    )

    model_config = ConfigDict(arbitrary_types_allowed=True)


class WorkspaceTool(ABC):
    """One tool on a workspace's filesystem or shell: a ``parameters()`` model and ``execute(args, ctx)``."""

    id: ClassVar[str]
    """Short, stable, LLM-facing tool name."""

    description: ClassVar[str] = ""
    """Long-form description, used only as the fallback for the tools whose
    description the registry (``primer.toolset.tool_docs``) does not own yet;
    a documented tool carries no text here (one source per tool)."""

    examples: ClassVar[list["ToolExample"]] = []
    """Structured worked examples rendered into the LLM-facing description;
    empty for a documented tool (the registry doc owns its examples)."""

    requires_workspace_context: ClassVar[bool] = True
    """When True, the runtime refuses to dispatch this tool unless the
    calling agent is attached to a workspace session. Default True
    because every workspace tool needs a session for state attribution
    and tmp-cache scoping."""

    read_only: ClassVar[bool] = False
    """True for a tool that only reads (``ls``, ``read``, ``glob``, ``grep``): a batch made only of such calls may run concurrently when
    ``WorkerConfig.parallel_readonly_tool_calls`` is on. Default False: a tool must opt in."""

    interruptible: ClassVar[bool] = True
    """Whether a Stop may CANCEL a running call of this tool. False for the file
    mutators (``write``, ``edit``, local and sandbox): their write runs in a
    background thread under the scope lock, so cancelling the await releases the
    lock while the thread still writes and a concurrent edit can lose an update
    (a torn file is not the risk: the writes are temp-file-plus-rename). The loop
    waits for such a call and records its real result, and abandons it only if
    the grace expires. Everything else (``exec`` above all) is cancelled."""

    self_bounded: ClassVar[bool] = False
    """True for a tool that bounds its own output (``read``, ``exec``): the
    runtime then skips the 50 KiB / 2000-line result cap for it, up to a hard
    ceiling, even when it cut nothing (``truncated=False``), so a window the
    model asked for is not spilled behind a preview. Grep and glob do not bound
    their own bytes and keep the default."""

    preview_args: ClassVar[tuple[str, ...] | None] = None
    """Dotted paths into this tool's arguments that an approval card may show (the Inbox preview allowlist, ``primer/common/preview_paths.py``).
    ``None`` declares nothing (the default rule applies: only arguments whose schema is a closed set are shown); ``()`` shows no value. Carried
    onto the tool's descriptor (``Tool.preview_args``); the operator's ``ToolApprovalPolicy.preview_args`` overrides it."""

    @abstractmethod
    def parameters(self) -> type[BaseModel]:
        """The Pydantic model of the arguments; the runtime validates against it before :meth:`execute`."""

    @abstractmethod
    async def execute(self, args: BaseModel, ctx: ToolCallContext) -> ToolResult:
        """Run with validated ``args``, honouring ``ctx.abort``; the output is truncated unless the tool sets
        ``truncated``.
        """


__all__ = [
    "ToolCallContext",
    "ToolResult",
    "WorkspaceTool",
]
