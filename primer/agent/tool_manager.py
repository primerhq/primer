"""Central tool-dispatch registry for the agent executors.

Composes any number of :class:`primer.int.ToolsetProvider`s with an
optional list of :class:`primer.workspace.WorkspaceTool`s and presents
a single ``list_tools`` / ``execute`` surface to the agent loop.

Routing rules:

* If ``call.name`` matches a key in the workspace-tool registry,
  dispatch via ``WorkspaceTool.execute`` (after building a
  :class:`primer.workspace.tool.ToolCallContext`).
* Otherwise, look up which :class:`ToolsetProvider` owns the tool
  (built lazily on the first ``list_tools`` call) and dispatch via
  ``ToolsetProvider.call``.

Errors:

* Unknown tool name -> :class:`UnsupportedContentError`.
* A toolset that cannot LIST its tools does not end the turn. An MCP toolset
  (``ToolsetProvider.lists_remotely``) that fails to list, needs a sign-in or
  does not answer within :data:`primer.agent.tool_listing.TURN_TOOLSET_LIST_TIMEOUT_S`
  is left out of the catalogue: :meth:`ToolExecutionManager.unavailable_toolsets`
  names its state (needs sign-in, unreachable, timed out, failed), the agent loop
  tells the model in those words, and a call that names one of its tools is
  answered with a tool error that carries the reason. Any other provider that
  fails to list still fails the turn.
* :class:`AuthRequiredError` raised by a CALL -> propagates so the workspace
  executor can transition the session to WAITING / ``_ToolApprovalWaiting``.
* Any other :class:`PrimerError` from a call -> caught and converted to a
  :class:`ToolResultPart` with ``error=True`` so the LLM can react
  rather than the executor crashing.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from primer.access.acting import acting_as
from primer.access.person import gate_identity, person_from_ref
from primer.agent import tool_listing
from primer.agent.approval import (
    ApprovalContext,
    ApprovalResolver,
    evaluate_approval_gate,
    card_baseline_of,
    resolve_preview,
)
from primer.agent.context_edits import ContextEditError
from primer.agent.context_tools import CTX_DELETE, CTX_REPLACE, CTX_TOOL_NAMES
from primer.agent.job_plan import MAIN_LANE, CallTraits
from primer.authz import _role_allows
from primer.common.log import redact_credentials
from primer.common.preview_paths import closed_set_names
from primer.common.toolset_ids import canonical_toolset_id
from primer.int.toolset import ToolsetProvider
from primer.model.chat import Tool, ToolCallPart, ToolCallResult, ToolResultPart, NOTIFYING_TOOL_RESULT
from primer.model.except_ import (
    AuthRequiredError,
    ConfigError,
    PrimerError,
    UnsupportedContentError,
)
from primer.model.principal import ActorRef, PrincipalRef
from primer.model.yield_ import ToolContext, ToolWaitPark, Yielded, YieldToWorker, wait_key
from primer.secret.placeholders import (
    SecretNotAvailableError,
    redact_exception_message,
    redact_result,
    resolve_arguments,
    secret_redaction,
)
from primer.secret.registry import all_pairs
from primer.observability import tracing as _tracing
import primer.observability.metrics as _metrics


if TYPE_CHECKING:
    from primer.agent.soft_compaction import ContextEditHandler
    from primer.workspace.session import AgentSession
    from primer.workspace.tool import WorkspaceTool


def _ctx_schema_error(schema: dict, arguments) -> str | None:
    """The first JSON-Schema error of ``arguments`` against a ctx__ tool's schema, or ``None``."""
    import jsonschema as _js

    if not isinstance(arguments, dict):
        return "arguments must be an object"
    errors = sorted(
        _js.Draft202012Validator(schema).iter_errors(arguments), key=lambda e: list(e.path)
    )
    return errors[0].message if errors else None


logger = logging.getLogger(__name__)

WORKSPACE_TOOLSET_ID = "workspace"
# The meta-dispatch tool (``primer.toolset._system_crud._call_tool_tool``, toolset ``primer.toolset._system_common.SYSTEM_TOOLSET_ID``): a gate on IT is a gate on whatever
# it runs, so its approval card also shows the inner tool's allowlisted arguments (``ToolExecutionManager._call_tool_inner_paths``).
_CALL_TOOL = ("system", "call_tool")

# Reserved toolset whose tools are workspace-session-only. An agent may
# bind it like any other toolset, but its tools are registered into the
# agent's live tool context ONLY when the agent runs in a workspace
# session. On a CHAT (chat_id set, no workspace session) they are dropped
# at resolution time so they never enter the chat's context window - the
# whole point of the workspace_ext toolset (context optimization).
WORKSPACE_EXT_TOOLSET_ID = "workspace_ext"

# Reserved toolset id for invoker-supplied per-invocation tools. Kept as
# a local constant (canonical home: primer.agent.external_tools) so the
# hot list/dispatch paths don't import that module unless a caller
# actually registered external tools.
_EXTERNAL_TOOLSET_ID = "external"

# Reserved toolset id for the server-defined client (browser) vocabulary.
# Canonical home: primer.toolset.client. Kept as a local constant so the
# hot list/dispatch paths never import that module.
_CLIENT_TOOLSET_ID = "client"

# Per-invocation GRANT toolsets. Their tools ride a single turn rather than
# being picked from the agent's ``tools`` list, so they bypass the agent
# allowlist in both the catalogue filter and the dispatch gate.
_GRANT_TOOLSET_IDS: frozenset[str] = frozenset(
    {_EXTERNAL_TOOLSET_ID, _CLIENT_TOOLSET_ID}
)

# Tool ids surfaced to the LLM are scoped as ``toolset_id<sep>bare_name`` so
# tools with colliding bare names across different toolsets stay
# distinguishable. The separator is ``__`` (two underscores) — chosen
# because most tool names are kebab-case or snake_case and rarely contain
# a double underscore in practice. ``ToolExecutionManager.list_tools``
# rejects bare ids that contain this separator.
_SCOPE_SEPARATOR = "__"

# ``system__call_tool`` forwards a call to ANOTHER toolset's tool, so whether a Stop may cancel it is decided by the
# tool it wraps (:meth:`ToolExecutionManager.is_interruptible_call`). Kept as a local constant, like the ids above.
_CALL_TOOL_ID = f"system{_SCOPE_SEPARATOR}call_tool"

# The tools that start a child run. Neighbours of them in one round run together (:func:`primer.agent.job_plan.plan_jobs`).
_STARTS_AGENT: frozenset[tuple[str, str]] = frozenset({("system", "invoke_agent"), ("workspace_ext", "invoke_graph")})

# How many ``call_tool`` wrappers the look-through follows. A chain longer than this is not something a model writes on
# purpose; it is treated as protected (when unsure, wait) rather than followed without bound.
_CALL_TOOL_LOOKTHROUGH_DEPTH = 4

# The longest ``name`` label the tool metrics carry (GS-38): an MCP server's tool names are its own, of any length.
_METRIC_LABEL_MAX = 128

# The output envelope every NON-ERROR tool result the model sees must fit in (review
# 2026-11-23 findings 2.6 + 5.4): toolset results (MCP and internal) had no cap at all,
# and the workspace cap was skipped when the tool itself reported ``truncated``. A
# result over the envelope is spilled to the session's tmp cache when one is bound,
# else reduced to a byte-bounded head and tail.
_TOOL_OUTPUT_MAX_BYTES = 50 * 1024
_TOOL_OUTPUT_MAX_LINES = 2000
# A preview line count, and the byte bound of a preview (a single 5 MiB line must not
# become the "preview").
_TOOL_OUTPUT_PREVIEW_LINES = 50


def _wrapped_call(arguments: object) -> tuple[str, dict] | None:
    """The (scoped tool id, arguments) a ``call_tool`` call wraps, or None when its arguments do not name a tool.

    Reads the advertised ``tool`` first and falls back to the legacy
    ``toolset_id``/``tool_name`` pair, which the ``call_tool`` handler still
    accepts (it is no longer advertised).
    """
    if not isinstance(arguments, dict):
        return None
    tool = arguments.get("tool")
    if isinstance(tool, str) and tool:
        inner = arguments.get("arguments")
        return tool, inner if isinstance(inner, dict) else {}
    toolset_id, tool_name = arguments.get("toolset_id"), arguments.get("tool_name")
    if not (isinstance(toolset_id, str) and toolset_id and isinstance(tool_name, str) and tool_name):
        return None
    inner = arguments.get("arguments")
    return f"{toolset_id}{_SCOPE_SEPARATOR}{tool_name}", inner if isinstance(inner, dict) else {}


async def _replay(tools: list[Tool]) -> AsyncIterator[Tool]:
    """A listing that was already fetched, as the async iterator ``provider.list_tools`` is, so the walk in ``list_tools`` has one shape."""
    for tool in tools:
        yield tool


def _without_credentials(result: ToolResultPart) -> ToolResultPart:
    """``result`` with the credentials a failure message can carry masked out of its text (security ticket 01a11fbc-d6de).

    An error result's text is whatever the tool's exception printed (httpx prints the whole request URL, userinfo and ``?api_key=`` included) or a
    child agent's or graph's failure body; it goes back into the model's context as the tool result, into the session record and, for an exposed
    tool, over MCP. A successful result is data and is returned as it was.
    """
    if not result.error or not isinstance(result.output, str):
        return result
    cleaned = redact_credentials(result.output)
    return result if cleaned == result.output else result.model_copy(update={"output": cleaned})


class ToolExecutionManager:
    """Registry that owns every tool the agent can invoke.

    Two kinds of dispatch entries:

    * **Toolset entry** -- backed by a :class:`ToolsetProvider`.
      Dispatch calls
      ``provider.call(tool_name=..., arguments=..., principal=...)``.
      Used for system tools and MCP servers.
    * **Workspace entry** -- backed by a :class:`WorkspaceTool` +
      its parent :class:`AgentSession`. Dispatch builds a
      :class:`ToolCallContext` and calls ``tool.execute(args, ctx)``.
      Used only by :class:`WorkspaceAgentExecutor`.

    Workspace-tool dispatch additionally wraps the result in the
    truncation envelope: if the returned ``output`` exceeds the
    workspace's truncation thresholds and the tool didn't already
    truncate, the manager writes the full output to
    ``session.cache_output(...)`` and replaces the result's ``output``
    field with a preview-plus-hint string.
    """

    def __init__(
        self,
        *,
        toolset_providers: dict[str, ToolsetProvider] | None = None,
        workspace_tools: "dict[str, WorkspaceTool] | None" = None,
        workspace_session: "AgentSession | None" = None,
        approval_resolver: ApprovalResolver | None = None,
        provider_registry: object | None = None,
        tools: list[str] | None = None,
        chat_id: str | None = None,
        graph_invocation_services: "Any | None" = None,
        initiated_by: "PrincipalRef | None" = None,
        external_tools: "list | None" = None,
        external_call_storage: "Any | None" = None,
        event_recorder: "Any | None" = None,
        turn_no: int | None = None,
        run_scope: "tuple[str, str] | None" = None,
        actor: ActorRef | None = None,
    ) -> None:
        # Optional platform event recorder: when wired (worker executor
        # builds), every dispatched call lands a ``tool.called`` event.
        self._event_recorder = event_recorder
        self._toolsets: dict[str, ToolsetProvider] = dict(toolset_providers or {})
        # Invoker-supplied per-invocation tools (spec: external tool
        # calls). Registered as one more toolset provider under the
        # reserved ``external`` id; its tools bypass the agent allowlist
        # because they are per-invocation grants, not Agent.tools entries.
        if external_tools:
            from primer.agent.external_tools import (
                EXTERNAL_TOOLSET_ID,
                ExternalToolsetProvider,
            )

            self._toolsets[EXTERNAL_TOOLSET_ID] = ExternalToolsetProvider(
                defs=list(external_tools),
                call_storage=external_call_storage,
            )
        self._workspace_tools: dict[str, "WorkspaceTool"] = dict(workspace_tools or {})
        self._workspace_session = workspace_session
        # ``(session_id, workspace_id)`` of the session this manager runs for when it has no session slot to read them from: a graph session
        # with no holder slot (``build_graph_executor``, review of #870 F6). Every identity it builds names them (``_scope``: each ToolContext, the
        # approval gate, the tool.called and llm.called events), so a tool called from inside that session never sees a call with no session at
        # all (which the reach rule reads as a person's, reaching every workspace). It gives the manager no workspace tools and no workspace_ext
        # tools: those need the slot itself.
        self._run_scope = run_scope
        self._approval_resolver = approval_resolver
        self._provider_registry = provider_registry
        self._chat_id = chat_id
        # Per-session GraphInvocationServices bundle for invoke_graph (typed
        # Any to avoid importing primer.graph here). None outside a
        # workspace-session dispatch; stamped onto the workspace ToolContext.
        self._graph_services = graph_invocation_services
        # Persisted attribution of the enclosing run (the workspace
        # session's own ``initiated_by``, or a richer per-call identity a
        # future MCP dispatch thread supplies). Stamped onto every
        # ``ToolContext`` this manager builds so a tool that creates a
        # child session (``create_workspace_session``) can propagate it —
        # see ``ToolContext.initiated_by``.
        self._initiated_by = initiated_by
        # The innermost acting entity this manager runs for (``ToolContext.actor``); None means the bound session's agent (:meth:`_actor`).
        self._actor_override = actor
        # 01a0518b: the enclosing session turn's own turn number, stamped
        # onto every ToolContext this manager builds (mirrors
        # initiated_by's propagation) so nested subagent calls
        # (system__invoke_agent) can read it straight off ctx and thread
        # it into their own run_agent_turn call unchanged - a nested call
        # belongs to the OUTER turn, not a freshly-minted one.
        self._turn_no = turn_no
        self._inform_sink: "Callable[[str], Awaitable[int]] | None" = None
        # The soft layer's ContextEditHandler (compaction controls): answers the
        # runtime ctx__ tools (primer.agent.context_tools) before any catalogue
        # routing, allowlist, approval or tool record. None (the default): a
        # ctx__ call answers "no such tool".
        self.context_edit_handler: "ContextEditHandler | None" = None
        # The agent's scoped-tool surface. Filters list_tools() to just
        # the listed ids and execute() rejects calls for anything else.
        # ``None`` means "no filter" — useful for callers that aren't
        # agent-driven (graph executors using a parent manager directly,
        # tests that want to enumerate everything a toolset exposes).
        # An *empty list* still means "no filter" so unconfigured manager
        # paths don't accidentally lock themselves out; callers that
        # want zero tools should construct the manager with an empty
        # ``toolset_providers`` dict instead. Stored as a frozenset for
        # O(1) membership tests on the hot dispatch path.
        self._tools_allowlist: frozenset[str] | None = (
            frozenset(tools) if tools else None
        )
        # Built lazily on first list_tools / execute.
        # Scoped tool id (``toolset_id__bare_name``) -> (toolset_id, bare_name).
        # Tool ids surfaced to the LLM are scoped to avoid collisions across
        # toolsets; dispatch splits the scope back to the bare name before
        # calling the underlying provider.
        self._tool_to_toolset: dict[str, tuple[str, str]] = {}
        # Scoped ids of every VISIBLE tool declared ``tool_class="notifying"``.
        # Filled beside the catalogue in ``list_tools`` (after the agent
        # allowlist filter), so the notifying set can never name a tool this
        # agent may not call; the agent loop reads it to pick the self-resume
        # branch.
        self._notifying: set[str] = set()
        # Scoped ids of every tool a Stop must NOT cancel (``Tool.interruptible`` False for a
        # toolset tool, ``WorkspaceTool.interruptible`` False for a workspace tool), VISIBLE TO
        # THIS AGENT OR NOT: ``system__call_tool`` reaches tools outside the agent's allowlist, and
        # :meth:`is_interruptible_call` must still find their declaration. Filled in ``list_tools``;
        # the loop asks only once a Stop has fired.
        self._uninterruptible: set[str] = set()
        # Scoped ids of the tools declared ``read_only`` (``Tool.read_only``): the only ones a batch may run concurrently
        # (:meth:`is_parallel_safe`), and only when ``parallel_readonly_tool_calls`` is on.
        self._read_only: set[str] = set()
        # Scoped workspace-tool id (``workspace__bare_name``) -> bare_name.
        # Separate map so dispatch can look up the WorkspaceTool from
        # ``_workspace_tools`` (still keyed by bare name).
        self._workspace_scoped: dict[str, str] = {}
        # Scoped tool id -> its descriptor, EVERY tool the toolsets and the workspace offer, visible to this agent or not (like the routing table
        # and ``_uninterruptible``): the approval park resolves the card's allowlist from the descriptor (``resolve_preview``), and a tool reached
        # through ``call_tool`` was never in the visible catalogue.
        self._descriptors: dict[str, Tool] = {}
        self._catalogue: list[Tool] | None = None
        # Toolset id -> why it was left out of THIS manager's catalogue (an MCP toolset that could not list its tools): the
        # reason a call into it answers, and the state the model is told (a fixed word, never the server's text). Set with
        # the catalogue and kept for the manager's life; the manager is built per turn, so the next turn lists the toolset
        # again (no tool-list cache).
        self._unavailable: dict[str, str] = {}
        self._unavailable_states: dict[str, str] = {}
        self._index_lock = asyncio.Lock()

        if self._workspace_tools and self._workspace_session is None:
            raise ConfigError(
                "ToolExecutionManager: workspace_tools requires a "
                "workspace_session for dispatch context"
            )

    @property
    def toolset_providers(self) -> dict[str, ToolsetProvider]:
        """Snapshot of registered toolset providers, keyed by toolset id.

        Returned as a shallow copy so callers can iterate or reuse the
        mapping without mutating internal state. Used by composers
        (e.g. :class:`primer.graph.WorkspaceGraphExecutor`) that need
        to merge a base manager's providers with workspace-bound
        tools into a fresh manager.
        """
        return dict(self._toolsets)

    def set_inform_sink(self, sink: "Callable[[str], Awaitable[int]] | None") -> None:
        """Attach the one-way inform sink used by the inform_user tool."""
        self._inform_sink = sink

    @property
    def event_recorder(self):
        """The wired platform event recorder, or None.

        Read by the shared model-call loop so ``llm.called`` rides the
        same wiring as ``tool.called`` without a second thread-through.
        """
        return self._event_recorder

    def _scope(self) -> tuple[str | None, str | None, str | None]:
        """``(session_id, workspace_id, agent_id)`` of the session this manager runs for: its slot's, else ``run_scope``'s (a graph session with
        no holder slot; no agent), else Nones.

        The ONE source of the run's session identity (review of #874, G1): the ToolContext of every call (:meth:`context_for`), the approval
        gate's context and park key, the ``tool.called`` event and, through :attr:`workspace_session_scope`, the ``llm.called`` one.
        """
        sess = self._workspace_session
        if sess is not None:
            return getattr(sess, "session_id", None), getattr(sess, "workspace_id", None), getattr(sess, "agent_id", None)
        if self._run_scope is not None:
            return self._run_scope[0], self._run_scope[1], None
        return None, None, None

    def _actor(self) -> ActorRef | None:
        """The run's actor: the one the builder set, else the bound session's agent, else None."""
        if self._actor_override is not None:
            return self._actor_override
        agent_id = self._scope()[2]
        return ActorRef(kind="agent", id=agent_id) if agent_id else None

    @property
    def workspace_session_scope(self) -> tuple[str | None, str | None]:
        """(session_id, workspace_id) of the session this manager runs for (:meth:`_scope`), or Nones."""
        session_id, workspace_id, _ = self._scope()
        return session_id, workspace_id

    @classmethod
    def for_workspace(
        cls,
        *,
        toolset_providers: dict[str, ToolsetProvider],
        session: "AgentSession",
        approval_resolver: ApprovalResolver | None = None,
        provider_registry: object | None = None,
        tools: list[str] | None = None,
        graph_invocation_services: "Any | None" = None,
        initiated_by: "PrincipalRef | None" = None,
        external_tools: "list | None" = None,
        external_call_storage: "Any | None" = None,
        event_recorder: "Any | None" = None,
        turn_no: int | None = None,
        actor: ActorRef | None = None,
        parallel_readonly: bool = False,
    ) -> "ToolExecutionManager":
        """Build a manager pre-wired for a :class:`WorkspaceAgentExecutor`.

        Pulls the workspace tool list off ``session.workspace_tools``
        and registers it; ``toolset_providers`` are passed through.
        ``tools`` (when supplied) is the agent's scoped tool surface —
        see :class:`primer.model.agent.Agent.tools`.
        ``graph_invocation_services`` (when supplied) wires invoke_graph
        so the dispatched tool can run a child graph in this session.
        ``initiated_by`` (when supplied) is the enclosing session's own
        attribution, propagated onto every ``ToolContext`` this manager
        builds — see ``ToolContext.initiated_by``. ``turn_no`` (when
        supplied) is the enclosing session's own turn number, propagated
        the same way — see ``ToolContext.turn_no``.
        """
        ws_tools = {t.id: t for t in session.workspace_tools}
        manager = cls(
            event_recorder=event_recorder,
            toolset_providers=toolset_providers,
            workspace_tools=ws_tools,
            workspace_session=session,
            approval_resolver=approval_resolver,
            provider_registry=provider_registry,
            tools=tools,
            graph_invocation_services=graph_invocation_services,
            initiated_by=initiated_by,
            external_tools=external_tools,
            external_call_storage=external_call_storage,
            turn_no=turn_no,
            actor=actor,
        )
        manager.parallel_readonly_tool_calls = parallel_readonly
        return manager

    def rebind_workspace(
        self,
        session: "AgentSession",
        *,
        initiated_by: "PrincipalRef | None" = None,
    ) -> "ToolExecutionManager":
        """A new manager bound to ``session``, preserving everything else.

        The graph path composes the workspace's tools onto per-node
        managers by rebuilding them. Rebuilding from scratch was how a
        node lost the agent allowlist and the approval resolver at once:
        every tool in every granted toolset offered, and no gate able to
        fire. Deriving from the live manager keeps the security-relevant
        state in one place, so a new constructor argument cannot be
        silently dropped by a second call site again.
        """
        return type(self).for_workspace(
            toolset_providers=dict(self._toolsets),
            session=session,
            approval_resolver=self._approval_resolver,
            provider_registry=self._provider_registry,
            event_recorder=self._event_recorder,
            tools=(
                list(self._tools_allowlist)
                if self._tools_allowlist is not None
                else None
            ),
            graph_invocation_services=self._graph_services,
            initiated_by=initiated_by or self._initiated_by,
            turn_no=self._turn_no,
            actor=self._actor_override,
            parallel_readonly=self.parallel_readonly_tool_calls,
        )

    async def list_tools(
        self,
        *,
        principal: str | None = None,
    ) -> list[Tool]:
        """Merged catalogue across every dispatcher.

        Emitted ``Tool.id`` values are scoped: ``toolset_id__bare_name``.
        Bare tool ids that already contain ``__`` raise :class:`ConfigError`
        because the double underscore is reserved as the scope separator.

        A toolset whose provider lists remotely (``lists_remotely``: MCP) is listed
        first, all of them at once and each bounded
        (:func:`primer.agent.tool_listing.list_remote_toolset`). One that cannot
        list is LEFT OUT instead of failing the turn, and
        :meth:`unavailable_toolsets` says why. Cancelling this call cancels those
        listings and is never absorbed.

        The listing acts as the run's person (``initiated_by``), whoever the calling task inherited (access-control P5 Task 1): an MCP toolset
        sends that person's OAuth token, and nobody else's.
        """
        with acting_as(person_from_ref(self._initiated_by)):
            return await self._list_tools(principal=principal)

    async def _list_tools(self, *, principal: str | None) -> list[Tool]:
        async with self._index_lock:
            if self._catalogue is not None:
                return list(self._catalogue)
            catalogue: list[Tool] = []
            unavailable: dict[str, str] = {}
            unavailable_states: dict[str, str] = {}
            # The ``workspace_ext`` toolset is special: its tools are
            # registered into the agent's tool context ONLY inside a
            # workspace session. On a chat (no workspace session) they are
            # suppressed even if the agent bound them, so the high-token
            # workspace-only yielding tools never enter chat context. The
            # chat path constructs this manager with ``chat_id`` set and no
            # ``workspace_session``; the workspace path always has a
            # ``workspace_session``. We key on the session being absent so
            # any non-session caller (chats and bare managers) gets the
            # filter - these tools require a session to function anyway.
            suppress_workspace_ext = self._workspace_session is None
            # What the run's person may use of each toolset (access-control P4 Task 2), BEFORE any remote listing: a toolset the person
            # may use no tool of is never contacted, so it costs no connection and no sign-in prompt, and is noticed instead.
            use = await self._tool_use()
            for toolset_id, usable in use.items():
                if usable is not None and not usable:
                    unavailable[toolset_id] = tool_listing.NO_ACCESS
                    unavailable_states[toolset_id] = tool_listing.NO_ACCESS
            # The remote toolsets (MCP) are listed first and together, so one that hangs costs the turn its bound once,
            # not once per toolset. The walk below then takes them in registration order like every other toolset.
            remote = await self._list_remote_toolsets(
                principal=principal, skip_workspace_ext=suppress_workspace_ext, skip=frozenset(unavailable),
            )
            # Toolset-provider tools (each provider yields tools by their
            # bare name; we scope on the way out).
            for toolset_id, provider in self._toolsets.items():
                if (
                    suppress_workspace_ext
                    and toolset_id == WORKSPACE_EXT_TOOLSET_ID
                ):
                    # Drop the whole workspace_ext toolset from the visible
                    # catalogue in a chat context. The routing table is also
                    # left unpopulated for these ids, so a model that somehow
                    # references one gets the standard "not registered"
                    # rejection in ``_execute_inner``.
                    continue
                if toolset_id in unavailable:
                    continue  # no usable tool for this person: noticed above, nothing of it listed
                usable = use.get(toolset_id)
                listing = remote.get(toolset_id)
                if listing is not None and listing.reason is not None:
                    # Cannot list: left out of the turn, nothing of it enters the routing table.
                    unavailable[toolset_id] = listing.reason
                    unavailable_states[toolset_id] = listing.state or tool_listing.FAILED
                    logger.warning(
                        "ToolExecutionManager: toolset left out of the turn; it cannot list its tools",
                        extra={"toolset": toolset_id, "reason": listing.reason, "state": unavailable_states[toolset_id]},
                    )
                    if listing.error is not None:
                        # The one line above is what the usual log level and the model see. A bug inside the provider is not a
                        # server that is down, so its traceback is kept where a developer turns it on.
                        logger.debug(
                            "ToolExecutionManager: why the toolset could not list its tools",
                            extra={"toolset": toolset_id},
                            exc_info=listing.error,
                        )
                    continue
                async for t in (
                    provider.list_tools(principal=principal)
                    if listing is None
                    else _replay(listing.tools)
                ):
                    if _SCOPE_SEPARATOR in t.id:
                        raise ConfigError(
                            f"tool {t.id!r} from toolset {toolset_id!r} "
                            f"contains {_SCOPE_SEPARATOR!r} which is "
                            "reserved as the scope separator"
                        )
                    # Per-tool workspace-only suppression (additive to the
                    # workspace_ext toolset-id skip above): a tool that
                    # declares ``requires_workspace`` reads ctx.workspace_id
                    # for file I/O and only functions inside a workspace
                    # session. Outside one (chats, bare managers) drop it
                    # entirely - do NOT populate the routing table - so it
                    # never enters chat context AND a model that somehow
                    # references it gets the standard "not registered"
                    # UnsupportedContentError in ``_execute_inner``, exactly
                    # like the workspace_ext toolset-id skip. Read straight
                    # off the descriptor (mirrors the ``toolset_id`` check
                    # above); ``InternalToolsetProvider.requires_workspace``
                    # is the same flag surfaced for the MCP guard. Keyed on
                    # the same session-absent condition.
                    if suppress_workspace_ext and t.requires_workspace:
                        continue
                    if usable is not None and t.id not in usable:
                        # A tool the person may not use stays out of the routing table too, so it is not reachable by any door.
                        unavailable_states[toolset_id] = tool_listing.SOME_TOOLS
                        continue
                    scoped_id = f"{toolset_id}{_SCOPE_SEPARATOR}{t.id}"
                    # Routing table is built unconditionally so an
                    # allowlist hit still resolves; the visible
                    # catalogue is filtered below.
                    self._tool_to_toolset[scoped_id] = (toolset_id, t.id)
                    self._descriptors[scoped_id] = t
                    # Recorded before the allowlist filter, like the routing table: a tool this agent
                    # cannot call directly can still be reached through ``call_tool``.
                    if not t.interruptible:
                        self._uninterruptible.add(scoped_id)
                    if getattr(t, "read_only", False):
                        self._read_only.add(scoped_id)
                    # External tools bypass the agent allowlist: they are
                    # per-invocation grants carried by the triggering
                    # message, not entries in Agent.tools.
                    if (
                        self._tools_allowlist is not None
                        and toolset_id not in _GRANT_TOOLSET_IDS
                        and scoped_id not in self._tools_allowlist
                    ):
                        continue
                    if t.tool_class == "notifying":
                        self._notifying.add(scoped_id)
                    scoped_tool = t.model_copy(update={"id": scoped_id})
                    catalogue.append(scoped_tool)
            # Workspace tools (always under the WORKSPACE_TOOLSET_ID scope).
            # Workspace tools are agent-implicit and bypass the
            # allowlist — they're injected by the workspace binding,
            # not picked from a registered toolset, so the operator
            # never has to enumerate them in the agent definition.
            for ws_tool in self._workspace_tools.values():
                if _SCOPE_SEPARATOR in ws_tool.id:
                    raise ConfigError(
                        f"workspace tool {ws_tool.id!r} contains "
                        f"{_SCOPE_SEPARATOR!r} which is reserved as the "
                        "scope separator"
                    )
                scoped_id = (
                    f"{WORKSPACE_TOOLSET_ID}{_SCOPE_SEPARATOR}{ws_tool.id}"
                )
                descriptor = _workspace_tool_descriptor(ws_tool, scoped_id=scoped_id)
                catalogue.append(descriptor)
                self._descriptors[scoped_id] = descriptor
                self._workspace_scoped[scoped_id] = ws_tool.id
                # getattr: the ABC always has it, but tests (and embedders) hand in duck-typed tools.
                if not getattr(ws_tool, "interruptible", True):
                    self._uninterruptible.add(scoped_id)
                if getattr(ws_tool, "read_only", False):
                    self._read_only.add(scoped_id)
            # Together, once the walk is whole: a listing that fails or is cancelled halfway leaves neither behind.
            self._unavailable = unavailable
            self._unavailable_states = unavailable_states
            self._catalogue = catalogue
            return list(self._catalogue)

    async def _list_remote_toolsets(
        self,
        *,
        principal: str | None,
        skip_workspace_ext: bool,
        skip: frozenset[str] = frozenset(),
    ) -> dict[str, tool_listing.ToolListing]:
        """List every remote toolset at once, each bounded; toolset id -> what it answered.

        A provider is remote when it says so (``lists_remotely``). The flag is read with ``getattr(..., False) is True``
        so that a duck-typed fake, or a mock whose every attribute is truthy, is listed inline as it always was. The
        ``workspace_ext`` toolset is not asked on a chat, as in the walk. The bound is read from the module at the
        moment of listing, so a test can lower it.
        """
        remote = {
            toolset_id: provider
            for toolset_id, provider in self._toolsets.items()
            if getattr(provider, "lists_remotely", False) is True
            and not (skip_workspace_ext and toolset_id == WORKSPACE_EXT_TOOLSET_ID)
            and toolset_id not in skip
        }
        if not remote:
            return {}
        timeout_s = tool_listing.TURN_TOOLSET_LIST_TIMEOUT_S
        # gather, not a TaskGroup or a loop of waits: it is how the calling task's cancellation reaches every listing,
        # and ``list_remote_toolset`` answers its failures as values, so no sibling is ever cancelled for another's sake.
        listings = await asyncio.gather(
            *(
                tool_listing.list_remote_toolset(provider, principal=principal, timeout_s=timeout_s)
                for provider in remote.values()
            )
        )
        return dict(zip(remote, listings))

    async def _tool_use(self) -> dict[str, frozenset[str] | None]:
        """Toolset id -> the tools the run's person may use (``None``: every tool). Empty when the manager has no registry (tests only)."""
        registry = self._provider_registry
        sp = getattr(registry, "storage_provider", None)
        if sp is None:
            return {}
        from primer.access.person import person_from_ref
        from primer.access.tools import toolset_use

        return await toolset_use(sp, person_from_ref(self._initiated_by), self._toolsets)

    def unavailable_toolsets(self) -> dict[str, str]:
        """Toolset id -> the state of a toolset left out of this turn (an MCP toolset that could not list its tools); a copy.

        The state is a word of :data:`primer.agent.tool_listing.NOTICE_STATES` (needs sign-in, unreachable, timed out,
        failed), never the server's text: the agent loop reads this every model call and puts it in the SYSTEM message
        (:func:`primer.agent.tool_listing.with_system_notice`; audit G4-14). Empty until :meth:`list_tools` has run, and when
        nothing was left out. A call into one of these toolsets is answered with the full reason (:meth:`_left_out_toolset`).
        """
        return dict(self._unavailable_states)

    def _left_out_toolset(self, scoped_name: str) -> tuple[str, str] | None:
        """``(toolset id, reason)`` of the left-out toolset a scoped tool name belongs to, or ``None``.

        There is no routing entry for these tools (they were never listed), so the name is matched on its prefix; a
        toolset id may itself hold the separator, so the most specific id wins.
        """
        match: tuple[str, str] | None = None
        for toolset_id, reason in self._unavailable.items():
            if scoped_name.startswith(f"{toolset_id}{_SCOPE_SEPARATOR}") and (
                match is None or len(toolset_id) > len(match[0])
            ):
                match = (toolset_id, reason)
        return match

    #: Whether a batch of read-only calls may run concurrently (``WorkerConfig.parallel_readonly_tool_calls``; default OFF).
    parallel_readonly_tool_calls: bool = False

    async def is_parallel_safe(self, call: ToolCallPart) -> bool:
        """Whether THIS call may run beside its batch siblings: its tool is declared read-only, is not notifying, yielding or uninterruptible,
        and has no approval policy (a gated call parks the session and must be decided in order). ``call_tool`` is never parallel: the tool it
        forwards to is not looked through. Anything the manager does not know is not parallel."""
        name = call.name
        if name not in self._read_only or name in self._notifying or name in self._uninterruptible:
            return False
        descriptor = self._descriptors.get(name)
        if descriptor is None or descriptor.yields:
            return False
        if self._approval_resolver is not None:
            if name in self._workspace_scoped:
                toolset_id, tool_id = WORKSPACE_TOOLSET_ID, self._workspace_scoped[name]
            else:
                toolset_id, tool_id = self._tool_to_toolset.get(name, (None, None))
            if toolset_id is None or await self._approval_resolver.find(toolset_id=toolset_id, tool_name=tool_id) is not None:
                return False
        return True

    async def call_traits(self, call: ToolCallPart) -> CallTraits:
        """What decides this call's place in a round of tool jobs. ``call_tool`` is looked through: the tool it wraps decides.

        A tool nobody knows, and any built-in that can touch the workspace or the platform, is in the main lane.
        """
        if self._catalogue is None:
            await self.list_tools(principal=None)
        name, arguments = call.name, call.arguments
        for _ in range(_CALL_TOOL_LOOKTHROUGH_DEPTH):
            wrapped = _wrapped_call(arguments) if name == _CALL_TOOL_ID else None
            if wrapped is None:
                break
            name, arguments = wrapped
        descriptor = self._descriptors.get(name)
        if descriptor is None:
            return CallTraits(lane=MAIN_LANE, read_only=False, starts_agent=False)
        toolset_id, bare_name = self._tool_to_toolset.get(name, (None, None))
        lane: str | None = MAIN_LANE
        if descriptor.independent:
            lane = None
        elif toolset_id is not None and getattr(self._toolsets.get(toolset_id), "outside", False) is True:
            lane = canonical_toolset_id(toolset_id)
        return CallTraits(
            lane=lane,
            read_only=name in self._read_only,
            starts_agent=toolset_id is not None and (canonical_toolset_id(toolset_id), bare_name) in _STARTS_AGENT,
        )

    async def is_client_side(self, call: ToolCallPart) -> bool:
        """Whether the caller answers this call itself (an external tool), looking through ``call_tool``. A round with
        one stays inside the turn: its answer is the caller's, not a job's."""
        name, arguments = call.name, call.arguments
        for _ in range(_CALL_TOOL_LOOKTHROUGH_DEPTH):
            wrapped = _wrapped_call(arguments) if name == _CALL_TOOL_ID else None
            if wrapped is None:
                return name.startswith(f"{_EXTERNAL_TOOLSET_ID}__")
            name, arguments = wrapped
        return True  # wrapped too deep to tell

    async def is_task_claim_safe(self, call: ToolCallPart) -> bool:
        """Whether a graph node's call may leave the classic path as a task claim.

        S0 keeps every yielding call and every call with an approval policy on
        the classic path until durable human responder ordering is available.
        Unknown calls also stay classic so the ordinary dispatcher can return
        its established routing error without creating a task row. ``call_tool``
        is looked through: the tool it wraps must be claim-safe too.
        """
        if self._catalogue is None:
            await self.list_tools(principal=None)
        name, arguments = call.name, call.arguments
        for _ in range(_CALL_TOOL_LOOKTHROUGH_DEPTH):
            if not await self._is_claim_safe_tool(name):
                return False
            wrapped = _wrapped_call(arguments) if name == _CALL_TOOL_ID else None
            if wrapped is None:
                return True
            name, arguments = wrapped
        return False

    async def _is_claim_safe_tool(self, name: str) -> bool:
        descriptor = self._descriptors.get(name)
        if descriptor is None or descriptor.yields:
            return False
        if self._approval_resolver is None:
            return True
        if name in self._workspace_scoped:
            toolset_id, tool_id = WORKSPACE_TOOLSET_ID, self._workspace_scoped[name]
        else:
            toolset_id, tool_id = self._tool_to_toolset.get(name, (None, None))
        if toolset_id is None:
            return False
        if toolset_id == _EXTERNAL_TOOLSET_ID:
            return False  # the caller answers its own tool: such a round stays inside the turn
        policy = await self._approval_resolver.find(
            toolset_id=canonical_toolset_id(toolset_id), tool_name=tool_id,
        )
        return policy is None or not policy.enabled

    def is_notifying(self, tool_name: str) -> bool:
        """True iff the SCOPED ``tool_name`` was declared notifying.

        The index is built beside the VISIBLE catalogue, so it is a subset
        of what this agent may call. Anything else is False: a tool that
        never entered the routing table, and a tool the agent's allowlist
        hides, both fall through to the standard dispatch path and get the
        usual not-registered rejection instead of a synthetic success.
        """
        return tool_name in self._notifying

    def is_interruptible(self, tool_name: str) -> bool:
        """False iff the SCOPED ``tool_name`` is a tool a Stop must not cancel.

        The loop asks this only after a Stop has fired on a running call: an interruptible call is cancelled, one that
        is not (a file write, a multi-step mutator) is waited for and its real result recorded. The index is built by
        :meth:`list_tools`, which runs before the model can name a tool, so every tool a call can reach is in it. A name
        it does not know is interruptible (cancelling is the default; ``execute`` refuses an unknown tool anyway).
        """
        return tool_name not in self._uninterruptible

    def is_interruptible_call(self, call: ToolCallPart) -> bool:
        """False iff a Stop must not cancel THIS call: :meth:`is_interruptible`, looking through ``call_tool``.

        ``system__call_tool`` forwards inline to another toolset's tool, so cancelling it cancels that tool mid-write
        however the wrapped tool was declared; asking about the outer name alone made every ``interruptible=False``
        declaration bypassable through it. The wrapped (toolset_id, tool_name) is resolved against the same index (a
        ``call_tool`` wrapped in a ``call_tool`` is followed, to a bound), and the wrapped tool does not have to be one
        this agent may call directly. Arguments that do not name a tool fall back to the outer tool's own flag
        (``execute`` rejects them anyway); an unknown wrapped tool is interruptible, as for :meth:`is_interruptible`.
        """
        name, arguments = call.name, call.arguments
        for _ in range(_CALL_TOOL_LOOKTHROUGH_DEPTH):
            if name != _CALL_TOOL_ID:
                return self.is_interruptible(name)
            wrapped = _wrapped_call(arguments)
            if wrapped is None:
                return self.is_interruptible(name)
            name, arguments = wrapped
        return name != _CALL_TOOL_ID and self.is_interruptible(name)

    def context_for(self, call_id: str, *, principal: str | None = None) -> ToolContext | None:
        """The :class:`ToolContext` a toolset call ``call_id`` of this run is dispatched with, or ``None`` with no session and no chat.

        Yielding tools (ask_user, sleep, watch_files, ...) declare a ``ctx: ToolContext`` parameter so they can form session-scoped event
        keys and raise YieldToWorker; owner-dependent tools read the run's ``initiated_by`` off it. Built from the bound workspace session,
        else the chat; non-yielding handlers ignore it (the provider only injects ctx when the handler's signature declares it). Without it
        the generic toolset path crashes with a missing-argument TypeError before the session can ever park. ``principal`` is the string
        the outer dispatch received (:attr:`ToolContext.principal`): a tool that runs another tool for this run (``system__call_tool``)
        passes this same context on, so the inner tool sees the run's session, identity, turn and principal, never ones a model chose.
        A bare manager (no session, no chat: ``invoke_agent`` over MCP) has no context to give, and the inner role check ranks such a
        call as an ordinary user (:func:`primer.agent.inner_dispatch.run_principal`). A manager built for a session that has no slot
        (``run_scope``: a graph session with no holder) names that session and its workspace all the same.
        """
        if self._workspace_session is not None or self._run_scope is not None:
            session_id, workspace_id, agent_id = self._scope()
            return ToolContext(
                tool_call_id=call_id,
                session_id=session_id,
                workspace_id=workspace_id,
                inform=self._inform_sink,
                graph_services=self._graph_services,
                initiated_by=self._initiated_by,
                turn_no=self._turn_no,
                principal=principal,
                # The agent the approval gate names in its context (``ApprovalContext.agent_id``, below): a door that gates another tool for
                # this run reads it here, so a policy keyed on the agent fires through the door too (audit G6-7).
                agent_id=agent_id,
                actor=self._actor(),
            )
        if self._chat_id is not None:
            return ToolContext(
                tool_call_id=call_id,
                session_id=None,
                workspace_id=None,
                chat_id=self._chat_id,
                inform=self._inform_sink,
                initiated_by=self._initiated_by,
                turn_no=self._turn_no,
                principal=principal,
                actor=self._actor(),
            )
        return None

    async def execute(
        self,
        call: ToolCallPart,
        *,
        principal: str | None = None,
        bypass_approval: bool = False,
    ) -> ToolResultPart:
        """Dispatch one tool call; return a ToolResultPart for the LLM.

        ``call.name`` is the **scoped** id (``toolset_id__bare_name``) the
        catalog returned from :meth:`list_tools`. The dispatcher splits
        the scope and forwards the bare name to the underlying provider.

        If ``bypass_approval`` is True, the approval gate is skipped even
        when a resolver is configured. The worker's resume path sets this
        after the operator has approved the call.

        The call acts as the run's person (``initiated_by``), whoever the calling task inherited (access-control P5 Task 1): its writes are
        attributed to that person and an MCP toolset sends that person's OAuth token.
        """
        with acting_as(person_from_ref(self._initiated_by)):
            return await self._execute(call, principal=principal, bypass_approval=bypass_approval)

    async def _detach_yield(self, call: ToolCallPart, exc: YieldToWorker) -> ToolResultPart | None:
        """The detach decision for one yield (non-blocking waits, Task 2).

        Returns the call's immediate answer when the yield detaches - a
        stored ``SessionWait`` and the ``wait_call_result`` shape - and
        ``None`` when the yield stays a park (a graph node, an ask_user, an
        approval, a client tool: ``is_detachable``), or when there is no
        session/workspace to store the wait for or no storage to store it
        in (a chat-only invocation parks as today).
        """
        import json as _json

        from primer.agent.wait_detach import is_detachable
        from primer.graph._node_identity import current_graph_node_id
        from primer.session.waits import create_wait, wait_call_result

        yielded = exc.yielded
        if not is_detachable(yielded, node_id=current_graph_node_id()):
            return None
        session_id, workspace_id = self.workspace_session_scope
        if session_id is None or workspace_id is None:
            return None
        sp = getattr(self._provider_registry, "storage_provider", None)
        if sp is None:
            return None
        wait = await create_wait(
            sp, session_id=session_id, workspace_id=workspace_id,
            yielded=yielded, tool_call_id=call.id,
        )
        return ToolResultPart(id=call.id, output=_json.dumps(wait_call_result(wait)))

    async def _execute(self, call: ToolCallPart, *, principal: str | None, bypass_approval: bool) -> ToolResultPart:
        # The runtime context-edit tools (compaction controls): answered by the
        # soft layer before any catalogue routing, allowlist, approval or tool
        # record (primer.agent.context_tools).
        if call.name in CTX_TOOL_NAMES:
            return await self._answer_context_edit(call)
        import time as _time
        _tracer = _tracing.get_tracer("primer.tool")
        _t0 = _time.monotonic()
        with _tracing.span(_tracer, "tool.exec") as _span:
            _span.set_attribute("tool.name", call.name)
            try:
                try:
                    result = _without_credentials(await self._execute_inner(
                        call, principal=principal, bypass_approval=bypass_approval,
                    ))
                except YieldToWorker as _yield_exc:
                    # Non-blocking waits (Task 2): a yield that detaches
                    # becomes a stored SessionWait and the call answers at
                    # once; a yield that stays attached (a graph node, an
                    # ask_user, an approval, a client tool) re-raises and
                    # parks as it always did.
                    _wait_result = await self._detach_yield(call, _yield_exc)
                    if _wait_result is None:
                        raise
                    result = _wait_result
                # The 50 KiB / 2000-line envelope every tool result passes
                # through (finding 2.6): MCP and internal toolset results,
                # workspace results, and error results alike (a megabyte of
                # error text is as much context as one of output; review
                # 2026-11-23, 2.6 round 1). A bound session spills to its tmp
                # cache; without one (chat path) the model gets a
                # byte-bounded head and tail. A workspace tool that bounded
                # its own output (read/exec self-cap to TOOL_RESULT_CAP_BYTES,
                # reported via the reserved ``_self_capped`` metadata key)
                # opts out WITH a hard ceiling: re-capping would spill what
                # the tool deliberately kept (read's window note, exec's
                # stderr tail); anything above the ceiling is capped whatever
                # the flag says (5.4 stays closed).
                _meta = result.metadata
                _self_capped = bool(_meta and _meta.pop("_self_capped", None))
                if not _meta:
                    # Nothing left (or nothing was there): keep the field
                    # absent, as before the key existed.
                    result.metadata = None
                _capped = result.output
                if _self_capped:
                    from primer.workspace.local.tools._common import (
                        TOOL_RESULT_CAP_BYTES,
                    )

                    # 2 x the tool's own budget + room for its truncation note:
                    # more than that is not a self-bounded output anymore.
                    _self_capped_ceiling = 2 * TOOL_RESULT_CAP_BYTES + 4 * 1024
                    if len(result.output.encode("utf-8")) > _self_capped_ceiling:
                        _self_capped = False
                if not _self_capped:
                    _capped = await self._maybe_truncate_output(
                        result.output, self._workspace_session,
                        error=result.error,
                    )
                if _capped is not result.output:
                    # model_copy (not a rebuild): an error result keeps its
                    # ``error=True`` through the cap (round 0 rebuilt it as a
                    # success, review 2026-11-23, 2.6 round 1).
                    result = result.model_copy(update={"output": _capped})
                _metrics.tool_calls_total.labels(self._metric_label(call.name), "ok").inc()
                await self._emit_tool_called(call, ok=not result.error)
                return result
            except Exception as _exc:
                _metrics.tool_calls_total.labels(self._metric_label(call.name), "fail").inc()
                await self._emit_tool_called(call, ok=False)
                # A PrimerError here is a routing or gate answer the callers already handle; a park and a sign-in leave as they always did.
                if isinstance(_exc, (PrimerError, YieldToWorker, ToolWaitPark)):
                    raise
                # Anything else is the tool's own failure (W16, ruling D1): an error result and the turn goes on. On the claims path a raise
                # was retried as transient, re-running earlier side effects. The text is fixed: the exception's may carry paths or secrets.
                logger.exception("ToolExecutionManager: tool %r raised; answered as a tool error", call.name)
                _tracing.record_failure(_span, _exc)  # the span still says the call failed (masked, as an escaping exception was)
                return ToolResultPart(id=call.id, output=f"tool {call.name} failed with an internal error; see the server logs", error=True)
            finally:
                _metrics.tool_duration_seconds.labels(self._metric_label(call.name)).observe(
                    _time.monotonic() - _t0
                )

    async def _answer_context_edit(self, call: ToolCallPart) -> ToolResultPart:
        """Answer a ``ctx__delete`` / ``ctx__replace`` call through the soft layer.

        Argument validation against the tool schema answers ``validation-error``;
        a :class:`primer.agent.context_edits.ContextEditError` becomes a tool
        error of its kind (``not-found``, ``bad-request``); with no handler the
        call answers ``not-found`` (``no such tool``). The answer is the
        handler's one line; the edit it records (and only it) is the new stored
        data of a ctx__ call.
        """
        handler = self.context_edit_handler
        if handler is None:
            return ToolResultPart(id=call.id, output="no such tool", error=True)
        spec = CTX_DELETE if call.name == CTX_DELETE.id else CTX_REPLACE
        bad = _ctx_schema_error(spec.args_schema, call.arguments)
        if bad is not None:
            return ToolResultPart(id=call.id, output=f"validation-error: {bad}", error=True)
        try:
            if call.name == CTX_DELETE.id:
                answer = await handler.delete(list(call.arguments["ids"]))
            else:
                answer = await handler.replace(
                    int(call.arguments["first"]),
                    int(call.arguments["last"]),
                    str(call.arguments["text"]),
                )
        except ContextEditError as exc:
            return ToolResultPart(id=call.id, output=f"{exc.kind}: {exc}", error=True)
        return ToolResultPart(id=call.id, output=answer, error=False)

    def _metric_label(self, name: str) -> str:
        """The ``name`` label a call is counted under (GS-38): its scoped id when the routing table knows it, else ``unknown``, so a model
        that invents names adds one series, not one per name."""
        if name in self._workspace_scoped or name in self._tool_to_toolset:
            return name[:_METRIC_LABEL_MAX]
        return "unknown"

    async def _emit_tool_called(self, call: ToolCallPart, *, ok: bool) -> None:
        """Land a ``tool.called`` on the platform event log (when wired).

        The recorder swallows its own failures, and a yielded call (the
        park path raises through execute) records ok=False here then a
        fresh event on the resumed dispatch: the log narrates attempts,
        not tool semantics.
        """
        if self._event_recorder is None:
            return
        session_id, workspace_id, _ = self._scope()
        await self._event_recorder.emit(
            "tool.called",
            session_id=session_id,
            workspace_id=workspace_id,
            payload={"tool": call.name, "ok": ok},
        )

    def _unknown_tool_hint(self, name: str) -> str:
        """The closing hint the unknown-tool error appends, never a dispatch:
        the tools on this turn's surface whose bare name (the part after the
        first scope separator) equals the called bare name, up to three when
        several share it; with none, one close full-name match (difflib,
        cutoff 0.8). The pool is filtered by exactly the rules the dispatch
        gate applies - the agent's registered tool list when it is narrower
        than the routing table, and the provider's role floor for this
        run's principal - so the hint never names a tool the agent may not
        call; workspace tools bypass both gates at dispatch and stay
        candidates. A provider without a readable role floor is skipped -
        fail closed, never suggest a tool whose role cannot be read - and
        the whole computation fails closed to empty: the hint decorates the
        error and must never replace it. A table key without the separator
        carries no bare name and is skipped. Empty when nothing matches,
        keeping the existing message as is for the callers and tests that
        match its text."""
        try:
            candidates: list[str] = []
            for scoped, (toolset_id, bare) in self._tool_to_toolset.items():
                if _SCOPE_SEPARATOR not in scoped:
                    continue
                if (
                    self._tools_allowlist is not None
                    and toolset_id not in _GRANT_TOOLSET_IDS
                    and scoped not in self._tools_allowlist
                ):
                    continue
                provider = self._toolsets.get(toolset_id)
                if provider is not None:
                    required_role = getattr(provider, "required_role", None)
                    if required_role is None or not _role_allows(
                        self._initiated_by, required_role(bare)
                    ):
                        continue
                candidates.append(scoped)
            for scoped in self._workspace_scoped:
                if _SCOPE_SEPARATOR not in scoped:
                    continue
                candidates.append(scoped)
            parts = name.split(_SCOPE_SEPARATOR, 1)
            if len(parts) == 2 and parts[1]:
                matches = [s for s in candidates if s.split(_SCOPE_SEPARATOR, 1)[1] == parts[1]]
                if matches:
                    return "; did you mean " + ", ".join(f"'{m}'" for m in matches[:3]) + "?"
            close = difflib.get_close_matches(name, candidates, n=1, cutoff=0.8)
            if close:
                return f"; did you mean '{close[0]}'?"
            return ""
        except Exception:
            logger.debug("unknown-tool hint failed; keeping the plain error", exc_info=True)
            return ""

    async def _execute_inner(
        self,
        call: ToolCallPart,
        *,
        principal: str | None = None,
        bypass_approval: bool = False,
    ) -> ToolResultPart:
        """Internal dispatch — routes to workspace or toolset provider."""
        # Lazy-build the index if list_tools wasn't called yet.
        if self._catalogue is None:
            await self.list_tools(principal=principal)

        # Workspace tools first: they share the toolset-call routing table
        # via ``_workspace_scoped`` (scoped_id -> bare_name).
        ws_bare = self._workspace_scoped.get(call.name)
        if ws_bare is not None:
            # Resolve toolset/bare name for workspace tools for the gate.
            toolset_id = "workspace"
            bare_name = ws_bare
        else:
            entry = self._tool_to_toolset.get(call.name)
            if entry is None:
                left_out = self._left_out_toolset(call.name)
                if left_out is not None:
                    # The model names a tool of a toolset that could not list this turn (from an earlier turn's history,
                    # or a guess): nothing is dispatched, and it is told why instead of "unknown tool".
                    left_out_id, reason = left_out
                    return ToolResultPart(
                        id=call.id,
                        output=f"toolset {left_out_id} is unavailable this turn: {reason}",
                        error=True,
                    )
                raise UnsupportedContentError(
                    f"unknown tool {call.name!r}; not registered with any toolset "
                    f"or workspace{self._unknown_tool_hint(call.name)}"
                )
            toolset_id, bare_name = entry
            # Enforce the agent's scoped-tool surface: a model trying
            # to invoke a tool the agent didn't register must be
            # refused. The toolset provider knows about the tool (so
            # it's in the routing table) but the agent's ``tools``
            # list didn't include it.
            if (
                self._tools_allowlist is not None
                and toolset_id not in _GRANT_TOOLSET_IDS
                and call.name not in self._tools_allowlist
            ):
                raise UnsupportedContentError(
                    f"tool {call.name!r} is provided by the toolset "
                    f"but is not in the agent's registered tool list"
                )

        # Enforce the toolset provider's role floor before consulting the
        # approval resolver. Approval cannot grant a caller a role they do not
        # have, and an approval resume must not bypass this authorization.
        if ws_bare is None:
            denial = self._role_floor_denial(
                call,
                provider=self._toolsets[toolset_id],
                bare_name=bare_name,
            )
            if denial is not None:
                return denial

        # Approval gate: runs after routing and the role floor, before
        # dispatch.
        # The ``external`` pseudo-toolset is exempt by design: the caller
        # mediates every external call (it answers its own tool), so an
        # approval layer on top adds nothing, and a policy row targeting
        # the reserved id must not gate it.
        if (
            not bypass_approval
            and self._approval_resolver is not None
            and toolset_id != _EXTERNAL_TOOLSET_ID
        ):
            # The gate is keyed on the toolset as the platform knows it. An agent's ``tools`` entry or a graph node's ``tool_id`` may carry a retired prefix
            # (``_system__x``): the registry resolves it to the very provider ``system__x`` runs, so it meets the same policy, and a Rego or LLM gate reads the
            # current id on its context. ``toolset_id`` itself stays as written: it is the key of the routing table the call is dispatched through.
            gate_toolset_id = canonical_toolset_id(toolset_id)
            policy = await self._approval_resolver.find(
                toolset_id=gate_toolset_id, tool_name=bare_name,
            )
            if policy is not None and policy.enabled:
                # Derive identity from the bound workspace session so the
                # approval event key is session-scoped
                # (``tool_approval:<session_id>:<call_id>``). Without this
                # session_id falls back to "unknown" and every approval gate
                # shares one event key, so one session's respond spuriously
                # resumes another's. chat-surface approvals (no workspace
                # session) keep session_id=None for now (out of scope).
                scope_session_id, _, scope_agent_id = self._scope()
                ctx = ApprovalContext(
                    tool_name=bare_name,
                    toolset_id=gate_toolset_id,
                    arguments=call.arguments or {},
                    agent_id=scope_agent_id,
                    session_id=scope_session_id,
                    chat_id=getattr(self, "_chat_id", None),
                    requested_at=datetime.now(UTC),
                    identity=await gate_identity(
                        self._initiated_by, self._actor(), getattr(self._provider_registry, "storage_provider", None),
                    ),
                )
                verdict = await evaluate_approval_gate(
                    policy=policy,
                    context=ctx,
                    provider_registry=self._provider_registry,
                )
                if verdict.required:
                    from primer.agent.approval import approval_resume_metadata
                    # Lazy import: primer.graph (this contextvar's home
                    # package) imports primer.agent.tool_manager
                    # transitively at package-init time (base.py ->
                    # _agent_node.py -> here), so a module-level import
                    # the other direction would be circular. See the
                    # module docstring on primer.graph._node_identity.
                    from primer.graph._node_identity import (
                        current_graph_node_id,
                    )

                    session_or_chat = (
                        ctx.session_id or ctx.chat_id or "unknown"
                    )
                    if self._event_recorder is not None:
                        await self._event_recorder.emit(
                            "approval.requested",
                            session_id=ctx.session_id,
                            payload={
                                "tool": call.name,
                                "policy_id": policy.id,
                            },
                        )
                    # 01a0518f: fold the ambient graph node instance id
                    # (set only while a graph node's turn is in flight -
                    # see primer.graph._node_identity) into the event_key
                    # so concurrent fan-out siblings of the SAME node
                    # stop sharing one key when their raw provider
                    # tool_call_id collides. None (every non-graph path,
                    # e.g. a plain agent session or chat) keeps the
                    # existing shape byte-identical.
                    event_key = wait_key("tool_approval", session_or_chat, current_graph_node_id(), call.id)
                    raise YieldToWorker(
                        Yielded(
                            tool_name="_approval",
                            event_key=event_key,
                            timeout=policy.timeout_seconds,
                            # Built by the one shared builder, which
                            # stamps who may decide (P6: the evaluator's
                            # per-call spec, else the policy row's; None =
                            # anyone) for every approval park alike.
                            resume_metadata=approval_resume_metadata(
                                policy=policy,
                                verdict=verdict,
                                original_call={
                                    "id": call.id,
                                    "name": call.name,
                                    "arguments": call.arguments or {},
                                },
                                # Which arguments the Inbox card may show, resolved here where the descriptor and the policy
                                # are both in hand: the route that draws the card reads only this blob.
                                preview=self._preview_for(
                                    policy, call, toolset_id=gate_toolset_id, bare_name=bare_name,
                                    baseline=await card_baseline_of(
                                        self._approval_resolver, toolset_id=gate_toolset_id, tool_name=bare_name, arguments=call.arguments,
                                    ),
                                ),
                            ),
                        ),
                        tool_call_id=call.id,
                    )

        # Secret placeholders (spec 2.2): the listed argument fields (the exec
        # command, the web fetch headers) resolve for the person this run acts
        # as, after the approval gate (the card shows the placeholder) and
        # before dispatch. A named secret the run may not use is a forbidden
        # tool error naming the secret, never a silent empty string. The
        # transcript keeps what the model wrote: only the dispatched copy
        # carries the value.
        used: list[tuple[str, str]] = []
        secret_provider = getattr(self._provider_registry, "secret_provider", None)
        if secret_provider is not None:
            try:
                new_args, used = await resolve_arguments(
                    call.arguments or {},
                    identity=person_from_ref(self._initiated_by),
                    provider=secret_provider,
                )
            except SecretNotAvailableError as exc:
                return ToolResultPart(
                    id=call.id,
                    output=f"forbidden: secret {exc.name} is not available to this run",
                    error=True,
                )
            if used:
                call = call.model_copy(update={"arguments": new_args})

        # While the dispatch is in flight the value is masked in log records
        # (the log filter reads the in-flight set), and it is written back out
        # of the output - success or error - before it reaches the model, the
        # transcript or an event.
        with secret_redaction([value for _name, value in used]) if used else nullcontext():
            try:
                if ws_bare is not None:
                    result = await self._dispatch_workspace(call, bare_name=ws_bare)
                else:
                    result = await self._dispatch_toolset(
                        call,
                        toolset_id=toolset_id,
                        bare_name=bare_name,
                        principal=principal,
                    )
            except Exception as exc:
                # A tool that raised after its arguments were resolved can carry a
                # resolved value in its message: scrub it in place (this call's
                # pairs plus the process-wide registry, so a value resolved at
                # config time is scrubbed too), so the exception keeps its type
                # and its propagation and every envelope, log record or event the
                # caller builds from it carries the placeholder (spec 2.4).
                redact_exception_message(exc, used)
                raise
            # A tool that echoes an argument into its extras (the workspace
            # exec's metadata.command) leaks the same way as output (fix
            # round 3): the placeholder is written back into the whole
            # result, not only the output.
            if (result.output or result.metadata) and (used or all_pairs()):
                result = redact_result(result, used)
        return result

    def _preview_for(self, policy: Any, call: ToolCallPart, *, toolset_id: str, bare_name: str, baseline: Any = None) -> dict[str, Any]:
        """The allowlist stamp of this call's approval card (:func:`primer.agent.approval.resolve_preview`). A gate on ``system::call_tool`` is a gate on the tool it runs: unless
        the operator's own list decides, the inner tool's paths (its declaration, else its closed set) join the card as ``arguments.<path>`` when this manager holds the inner
        descriptor; an inner tool it does not hold has its arguments withheld."""
        preview = resolve_preview(policy=policy, tool=self._descriptors.get(call.name), arguments=call.arguments, baseline=baseline)
        if (toolset_id, bare_name) == _CALL_TOOL and preview["source"] != "policy":
            wrapped = _wrapped_call(call.arguments)
            inner = self._descriptors.get(wrapped[0]) if wrapped is not None else None
            if inner is not None:
                inner_paths = list(inner.preview_args) if inner.preview_args is not None else closed_set_names(inner.args_schema)
                preview["paths"].extend(f"arguments.{path}" for path in inner_paths)
        return preview

    # ---- Internals -------------------------------------------------------

    async def deliver_notifying(
        self,
        call: ToolCallPart,
        *,
        principal: str | None = None,
    ) -> ToolResultPart:
        """Dispatch one NOTIFYING-class call: never parks, always succeeds.

        The class is a contract, not a hint: no response is expected from
        any responder, so the handler's return value and its failures are
        both discarded and the caller always gets the synthetic success.
        A ``YieldToWorker`` raised under a notifying call is a contract
        violation (or an approval policy targeting one): it is swallowed
        here so the park machinery is never entered and the turn keeps
        running.
        """
        try:
            await self._execute_inner(call, principal=principal)
        except YieldToWorker:
            logger.warning(
                "ToolExecutionManager: notifying tool %r tried to park; "
                "delivery skipped and the turn continues",
                call.name,
            )
        except Exception as exc:  # noqa: BLE001 - delivery is best-effort
            logger.warning(
                "ToolExecutionManager: notifying tool %r raised; the turn "
                "continues (error=%s)",
                call.name,
                exc,
            )
        return ToolResultPart(
            id=call.id, output=NOTIFYING_TOOL_RESULT, error=False
        )

    def _role_floor_denial(
        self,
        call: ToolCallPart,
        *,
        provider: ToolsetProvider,
        bare_name: str,
    ) -> ToolResultPart | None:
        """Return the shared in-band denial when the invoker is below floor."""
        need = provider.required_role(bare_name)
        if _role_allows(self._initiated_by, need):
            return None
        return ToolResultPart(
            id=call.id,
            output=(
                f"access denied: tool {bare_name!r} requires the "
                f"{need!r} role"
            ),
            error=True,
        )

    async def _dispatch_toolset(
        self,
        call: ToolCallPart,
        *,
        toolset_id: str,
        bare_name: str,
        principal: str | None,
    ) -> ToolResultPart:
        provider = self._toolsets[toolset_id]
        # RBAC floor: enforce the tool's declared ``required_role`` against
        # this run's invoker, mirroring the MCP dispatch path
        # (primer.mcp.dispatch.invoke_exposed) so both surfaces gate on the
        # single source of truth. Without it a non-admin who authors an
        # agent whose ``tools`` list includes an admin-only system tool
        # (e.g. system__create_llm_provider) could run it. Denial is
        # returned IN-BAND (error=True) -- the same shape this method uses
        # to surface a PrimerError below -- so the LLM can react and the
        # provider handler never runs. ``self._initiated_by`` is the run's
        # persisted PrincipalRef; a None invoker fails closed (deny), which
        # is why every construction site threads a real ref or the system
        # fallback.
        denial = self._role_floor_denial(
            call,
            provider=provider,
            bare_name=bare_name,
        )
        if denial is not None:
            return denial
        # The run's context (session or chat, identity, turn, principal) for a handler that declares ``ctx``: see ``context_for``.
        ctx = self.context_for(call.id, principal=principal)
        try:
            result = await provider.call(
                tool_name=bare_name,
                arguments=call.arguments,
                principal=principal,
                ctx=ctx,
            )
        except AuthRequiredError:
            raise
        except PrimerError as exc:
            logger.warning(
                "ToolExecutionManager: toolset call failed; surfacing as "
                "tool result error",
                extra={
                    "tool": call.name,
                    "toolset": toolset_id,
                    "error": str(exc),
                },
            )
            return ToolResultPart(id=call.id, output=str(exc), error=True)
        # Surface any non-text content blocks (MCP image/audio/embedded
        # resource) so callers that relay tool-produced media can find them.
        media_blocks = None
        if result.extended:
            content = result.extended.get("content")
            if isinstance(content, list):
                media_blocks = [
                    c for c in content
                    if isinstance(c, dict)
                    and c.get("type") in ("image", "audio", "resource")
                ] or None
        return ToolResultPart(
            id=call.id,
            output=result.output,
            error=result.is_error,
            media=media_blocks,
        )

    async def _dispatch_workspace(
        self,
        call: ToolCallPart,
        *,
        bare_name: str,
    ) -> ToolResultPart:
        from primer.workspace.tool import ToolCallContext

        tool = self._workspace_tools[bare_name]
        sess = self._workspace_session
        assert sess is not None  # invariant from constructor

        try:
            args_model = tool.parameters().model_validate(call.arguments)
        except ValidationError as exc:
            # Genuine bad-args from the LLM: surface as a tool error so
            # the model can correct itself.
            logger.warning(
                "ToolExecutionManager: workspace-tool args validation failed",
                extra={"tool": call.name, "error": str(exc)},
            )
            return ToolResultPart(
                id=call.id,
                output=(
                    f"invalid arguments for {call.name}: the arguments you "
                    f"sent didn't match this tool's input schema. Fix the "
                    f"arguments and retry. Validation error:\n{exc}"
                ),
                error=True,
            )
        except Exception:
            # Programming bug in tool.parameters() (e.g. NameError) -- log
            # at ERROR with traceback so the operator sees it; still
            # return a tool error so the agent doesn't loop forever.
            logger.exception(
                "ToolExecutionManager: tool.parameters() raised unexpectedly",
                extra={"tool": call.name},
            )
            return ToolResultPart(
                id=call.id,
                output=(
                    f"internal error preparing arguments for {call.name}; "
                    "see server logs"
                ),
                error=True,
            )

        # ``model_construct`` skips Pydantic's ``is_instance_of`` check on the
        # ``session`` field. The check would otherwise prevent test doubles
        # from being passed through; the runtime call site has already
        # validated the session by handing us a live ``AgentSession``.
        ctx = ToolCallContext.model_construct(
            workspace_id=sess.workspace_id,
            session_id=sess.session_id,
            agent_id=sess.agent_id,
            call_id=call.id,
            abort=asyncio.Event(),
            session=sess,
            metadata_callback=None,
            ask_callback=None,
        )

        try:
            result = await tool.execute(args_model, ctx)
        except PrimerError as exc:
            logger.warning(
                "ToolExecutionManager: workspace tool failed; surfacing as "
                "tool result error",
                extra={"tool": call.name, "error": str(exc)},
            )
            return ToolResultPart(id=call.id, output=str(exc), error=True)

        # The 50 KiB / 2000-line envelope is applied at the single point every
        # result passes through (``_execute``, finding 5.4). A tool that bounded
        # its own output opts out of it WITH a hard ceiling (the ``_self_capped``
        # key below); the cap itself still owns everything else (review
        # 2026-11-23, 2.6 round 1).

        # ``_self_capped`` is reserved runtime state (not tool metadata): a
        # workspace tool that bounded its own output (read/exec self-cap to
        # TOOL_RESULT_CAP_BYTES) tells the single choke point (``_execute``)
        # not to re-cap and re-spill what the tool deliberately kept (review
        # 2026-11-23, 2.6 round 1). ``_execute`` reads and strips the key
        # before the result leaves, so nothing persists or displays it.
        # The flag -- NOT ``result.truncated`` -- decides: a tool that merely
        # reports a truncated window (grep's head_limit / search caps) does
        # not bound its own output and takes the standard envelope (X3.5:
        # the truncated flag rode grep/glob into the 2x self-cap allowance).
        metadata = result.metadata or None
        if getattr(tool, "self_bounded", False):
            metadata = {**(result.metadata or {}), "_self_capped": True}

        # UX reconcile wave 5: a workspace tool's own ToolResult.metadata
        # (grep's match_count/file_count, an edit's future diff-stat, ...)
        # used to be dropped here - the model never needed it (it is not
        # in `output`), but neither did anything downstream, so a UI chip
        # wanting an exact count had nothing to read.
        return ToolResultPart(
            id=call.id, output=result.output, error=False,
            metadata=metadata,
        )

    async def _maybe_truncate_output(
        self,
        output: str,
        session: "AgentSession | None",
        *,
        error: bool = False,
    ) -> str:
        # Threshold mirrors opencode's defaults: 2000 lines, 50 KiB.
        if (
            len(output.encode("utf-8")) <= _TOOL_OUTPUT_MAX_BYTES
            and output.count("\n") <= _TOOL_OUTPUT_MAX_LINES
        ):
            return output
        # The note says what actually happened: a capped error result must not
        # read as "the tool succeeded" (review 2026-11-23, 2.6 round 1).
        state = (
            "the tool failed and the error output was truncated"
            if error
            else "the tool succeeded but the output was truncated"
        )
        if session is not None:
            # Show the head as preview, plus the standard hint.
            cache_path = await session.cache_output(output)
            return (
                f"{_head_preview(output)}\n\n"
                f"[{state}]\n"
                f"Full output saved to: {cache_path}\n"
                "Use the read tool with offset/limit or grep to inspect "
                "specific sections; do NOT try to dump the file with cat."
            )
        # No session to spill to (chat path): head and tail, both byte-bounded (finding 2.6).
        return (
            f"{_head_preview(output)}\n\n"
            f"[{state}; the full output is not available]\n"
            f"End of the output:\n{_tail_preview(output)}"
        )


def _head_preview(output: str) -> str:
    """The first ``_TOOL_OUTPUT_PREVIEW_LINES`` lines of ``output``, at most
    ``_TOOL_OUTPUT_MAX_BYTES`` bytes (a preview is bounded in bytes, not only
    in lines: a single 5 MiB line must not become the whole preview).

    The head window is sliced off ``output`` FIRST (review 2026-11-23, 2.6
    round 1): ``splitlines`` over the whole output would materialise every
    line of a multi-megabyte string to keep the first 50."""
    out: list[str] = []
    size = 0
    for line in output[:_TOOL_OUTPUT_MAX_BYTES].splitlines():
        if len(out) >= _TOOL_OUTPUT_PREVIEW_LINES:
            break
        extra = len(line.encode("utf-8")) + (1 if out else 0)
        if size + extra > _TOOL_OUTPUT_MAX_BYTES:
            if not out:
                # One line over the budget: as much head as fits.
                out.append(
                    line.encode("utf-8")[: _TOOL_OUTPUT_MAX_BYTES].decode("utf-8", "ignore")
                )
            break
        out.append(line)
        size += extra
    return "\n".join(out)


def _tail_preview(output: str) -> str:
    """The last ``_TOOL_OUTPUT_PREVIEW_LINES`` lines of ``output``, at most
    ``_TOOL_OUTPUT_MAX_BYTES`` bytes.

    The tail window is sliced off ``output`` FIRST (review 2026-11-23, 2.6
    round 1), and the slice's leading partial line is dropped (the cut lands
    mid-line; a half line is not the start of the tail's last lines)."""
    tail = output[-_TOOL_OUTPUT_MAX_BYTES:]
    cut = tail.find("\n")
    if cut != -1:
        tail = tail[cut + 1:]
    out: list[str] = []
    size = 0
    for line in reversed(tail.splitlines()[-_TOOL_OUTPUT_PREVIEW_LINES:]):
        extra = len(line.encode("utf-8")) + (1 if out else 0)
        if size + extra > _TOOL_OUTPUT_MAX_BYTES:
            break
        out.append(line)
        size += extra
    return "\n".join(reversed(out))


def _workspace_tool_descriptor(
    ws_tool: "WorkspaceTool",
    *,
    scoped_id: str,
) -> Tool:
    """Convert a WorkspaceTool's ClassVars + parameters() into a Tool.

    The emitted ``Tool.id`` is the scoped form (``workspace__bare_name``)
    so the LLM sees a globally-unique id that won't collide with tools
    from other toolsets.

    The description and examples come from :func:`resolve_description`: the
    registry doc when the tool has one, else the class attributes (which
    stay for the tools whose batch has not documented them yet). The
    session catalogue (``primer/toolset/tool_catalog.py``) resolves the
    same tools through the same helper, so both read one description.
    """
    from primer.toolset.tool_docs import resolve_description

    args_schema = ws_tool.parameters().model_json_schema()
    bare_id = scoped_id.removeprefix(f"{WORKSPACE_TOOLSET_ID}{_SCOPE_SEPARATOR}")
    description, examples = resolve_description(
        toolset_id=WORKSPACE_TOOLSET_ID,
        tool_id=bare_id,
        fallback_description=ws_tool.description,
        fallback_examples=ws_tool.examples,
        args_schema=args_schema,
        scoped_id=scoped_id,
    )
    return Tool(
        id=scoped_id,
        description=description,
        toolset_id=WORKSPACE_TOOLSET_ID,
        args_schema=args_schema,
        examples=examples,
        interruptible=getattr(ws_tool, "interruptible", True),
        preview_args=getattr(ws_tool, "preview_args", None),
    )


async def invoke_one(
    *,
    provider: ToolsetProvider,
    tool_name: str,
    arguments: dict,
    principal: str | None,
) -> ToolCallResult:
    """Invoke a single tool against ``provider`` — no approval, no workspace branch.

    Used by the MCP server endpoint to call tools directly without an
    agent context. Wraps the call in the same OTel span + Prometheus
    counters as :meth:`ToolExecutionManager.execute` so traces and
    metrics stay unified across agent-driven and MCP-driven invocations.

    Parameters
    ----------
    provider
        The :class:`ToolsetProvider` that owns ``tool_name``.
    tool_name
        Bare tool name (e.g. ``"uuid_v4"``), not a scoped id
        (``"misc__uuid_v4"``). Resolution from scoped id back to
        (provider, bare_name) is the caller's responsibility.
    arguments
        Pre-parsed argument dict forwarded to ``provider.call``.
    principal
        Caller identity, propagated to the provider for upstream
        auth-binding (MCP toolsets) and audit. ``None`` for unauthenticated
        callers; providers tolerate this where their backend permits.

    Caller is responsible for:

    * **Allowlist filtering** — e.g. the MCP exposure config's
      ``allowed_tools`` set. This helper does not consult any allowlist.
    * **Hard-deny enforcement** — e.g.
      :func:`primer.mcp.safety.is_exposable`. This helper does not check
      hard-deny lists.
    * **Approval-policy filtering** — MCP excludes approval-gated tools
      from its allowlist; this function does not invoke
      :class:`ApprovalResolver` or raise :class:`YieldToWorker`.

    Errors raised by ``provider.call`` propagate unchanged. The caller
    decides how to translate them into a protocol-level error response.
    """
    import time as _time

    _tracer = _tracing.get_tracer("primer.tool")
    _t0 = _time.monotonic()
    with _tracing.span(_tracer, "tool.exec") as _span:
        _span.set_attribute("tool.name", tool_name)
        _span.set_attribute("tool.via", "mcp")
        try:
            result = await provider.call(
                tool_name=tool_name,
                arguments=arguments,
                principal=principal,
                ctx=None,
            )
            _metrics.tool_calls_total.labels(tool_name[:_METRIC_LABEL_MAX], "ok").inc()
            return result
        except Exception as _exc:
            _metrics.tool_calls_total.labels(tool_name[:_METRIC_LABEL_MAX], "fail").inc()
            raise
        finally:
            _metrics.tool_duration_seconds.labels(tool_name[:_METRIC_LABEL_MAX]).observe(
                _time.monotonic() - _t0
            )


__all__ = [
    "ToolExecutionManager",
    "WORKSPACE_TOOLSET_ID",
    "WORKSPACE_EXT_TOOLSET_ID",
    "invoke_one",
]
