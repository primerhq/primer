"""Tests for primer.agent.tool_manager.ToolExecutionManager."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

# Importing primer.workspace ensures ToolCallContext.model_rebuild() runs so
# the forward reference to AgentSession resolves before the manager
# constructs a context.
import primer.workspace  # noqa: F401
from primer.agent.tool_manager import ToolExecutionManager
from primer.model.chat import (
    Tool,
    ToolCallPart,
    ToolCallResult,
    ToolResultPart,
)
from primer.model.except_ import (
    AuthRequiredError,
    ConfigError,
    ProviderError,
    UnsupportedContentError,
)
from primer.model.principal import PrincipalRef
from primer.model.provider import McpConfig, StdioConfig, TransportType
from primer.toolset.mcp import McpToolsetProvider
from primer.toolset.workspace_ext import build_workspace_ext_toolset


# ---- Fakes ----------------------------------------------------------------


class _FakeToolsetProvider:
    """Fake :class:`ToolsetProvider` implementing the structural protocol."""

    def __init__(
        self,
        *,
        toolset_id: str,
        tools: list[Tool],
        roles: dict[str, str] | None = None,
    ) -> None:
        self._toolset_id = toolset_id
        self._tools = tools
        self._roles = roles or {}
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    def required_role(self, tool_name: str) -> str:
        # Mirror the real ToolsetProvider base: fail-closed to ``admin``
        # for any tool without an explicitly declared role.
        return self._roles.get(tool_name, "admin")

    async def list_tools(
        self, *, principal: str | None = None
    ) -> AsyncIterator[Tool]:
        for t in self._tools:
            yield t

    async def call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: str | None = None,
        ctx=None,
    ) -> ToolCallResult:
        self.calls.append((tool_name, arguments, principal))
        return ToolCallResult(output=f"{tool_name}({arguments})", is_error=False)


def _tool(name: str, *, toolset_id: str) -> Tool:
    return Tool(
        id=name,
        description=f"a test tool named {name}",
        toolset_id=toolset_id,
        args_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )


# ---- Toolset-provider routing ---------------------------------------------


class TestToolsetRouting:
    @pytest.mark.asyncio
    async def test_list_tools_merges_providers(self) -> None:
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        b = _FakeToolsetProvider(toolset_id="b", tools=[_tool("bar", toolset_id="b")])
        mgr = ToolExecutionManager(toolset_providers={"a": a, "b": b}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        tools = await mgr.list_tools()
        names = sorted(t.id for t in tools)
        # Tool ids are scoped as ``toolset_id__bare_name`` so collisions
        # across toolsets are impossible.
        assert names == ["a__foo", "b__bar"]

    @pytest.mark.asyncio
    async def test_execute_routes_to_owning_toolset(self) -> None:
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        b = _FakeToolsetProvider(toolset_id="b", tools=[_tool("bar", toolset_id="b")])
        mgr = ToolExecutionManager(toolset_providers={"a": a, "b": b}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        call = ToolCallPart(id="c-1", name="a__foo", arguments={"x": 1})
        result = await mgr.execute(call)
        assert isinstance(result, ToolResultPart)
        assert result.id == "c-1"
        assert "foo" in result.output
        assert a.calls == [("foo", {"x": 1}, None)]
        assert b.calls == []

    @pytest.mark.asyncio
    async def test_execute_passes_principal_through(self) -> None:
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        await mgr.execute(
            ToolCallPart(id="c", name="a__foo", arguments={}),
            principal="alice@example.com",
        )
        assert a.calls == [("foo", {}, "alice@example.com")]

    @pytest.mark.asyncio
    async def test_execute_unknown_tool_raises_unsupported(self) -> None:
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError):
            await mgr.execute(ToolCallPart(id="c", name="not_a_tool", arguments={}))

    @pytest.mark.asyncio
    async def test_execute_propagates_provider_error_as_tool_result(self) -> None:
        class _Boom(_FakeToolsetProvider):
            async def call(self, *, tool_name, arguments, principal=None, ctx=None):
                raise ProviderError("upstream broke")

        a = _Boom(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        result = await mgr.execute(ToolCallPart(id="c", name="a__foo", arguments={}))
        assert result.error is True
        assert "upstream broke" in result.output

    @pytest.mark.asyncio
    async def test_execute_propagates_auth_required(self) -> None:
        class _NeedAuth(_FakeToolsetProvider):
            async def call(self, *, tool_name, arguments, principal=None, ctx=None):
                raise AuthRequiredError(
                    "oauth needed",
                    auth_url="https://example.com/oauth",
                    state="opaque",
                )

        a = _NeedAuth(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(AuthRequiredError):
            await mgr.execute(ToolCallPart(id="c", name="a__foo", arguments={}))

    @pytest.mark.asyncio
    async def test_execute_lazy_lists_tools_when_not_called_first(self) -> None:
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        result = await mgr.execute(ToolCallPart(id="c", name="a__foo", arguments={}))
        assert result.id == "c"


# ---- Workspace-tool routing -----------------------------------------------


class TestAgentToolFilter:
    """``tools`` narrows the manager to exactly the scoped ids the
    agent registered — never a whole toolset. Mirrors what the worker
    + chat WS handler pass when building the manager from
    :attr:`Agent.tools`."""

    @pytest.mark.asyncio
    async def test_list_tools_filters_to_registered_scoped_ids(self) -> None:
        a = _FakeToolsetProvider(
            toolset_id="a",
            tools=[
                _tool("foo", toolset_id="a"),
                _tool("bar", toolset_id="a"),
                _tool("baz", toolset_id="a"),
            ],
        )
        mgr = ToolExecutionManager(
            toolset_providers={"a": a},  # type: ignore[arg-type]
            tools=["a__foo", "a__baz"],
        )
        tools = await mgr.list_tools()
        assert sorted(t.id for t in tools) == ["a__baz", "a__foo"]

    @pytest.mark.asyncio
    async def test_execute_rejects_unregistered_tool(self) -> None:
        a = _FakeToolsetProvider(
            toolset_id="a",
            tools=[_tool("foo", toolset_id="a"), _tool("bar", toolset_id="a")],
        )
        mgr = ToolExecutionManager(
            toolset_providers={"a": a},  # type: ignore[arg-type]
            tools=["a__foo"],
            initiated_by=PrincipalRef.system(),
        )
        await mgr.list_tools()
        # a__foo is registered and routes correctly.
        ok = await mgr.execute(ToolCallPart(id="c1", name="a__foo", arguments={}))
        assert ok.error is False
        assert a.calls == [("foo", {}, None)]
        # a__bar is provided by the toolset but the agent didn't list
        # it — must be refused so the operator's narrowed surface
        # actually load-bears.
        with pytest.raises(
            UnsupportedContentError, match="not in the agent's registered tool list",
        ):
            await mgr.execute(ToolCallPart(id="c2", name="a__bar", arguments={}))

    @pytest.mark.asyncio
    async def test_none_tools_keeps_unfiltered_behaviour(self) -> None:
        """``tools=None`` keeps the legacy 'no filter' semantic for
        non-agent callers (graph executors using a parent manager,
        tests that want to enumerate everything a toolset exposes).
        Agent paths always pass ``agent.tools`` explicitly so they
        never hit this branch."""
        a = _FakeToolsetProvider(
            toolset_id="a",
            tools=[_tool("foo", toolset_id="a"), _tool("bar", toolset_id="a")],
        )
        mgr = ToolExecutionManager(
            toolset_providers={"a": a},  # type: ignore[arg-type]
            tools=None,
        )
        tools = await mgr.list_tools()
        assert sorted(t.id for t in tools) == ["a__bar", "a__foo"]


class _FakeWorkspaceTool:
    """Fake :class:`WorkspaceTool` implementing the structural protocol."""

    id = "fake_ws_tool"
    description = "a fake workspace tool"
    examples: list = []
    requires_workspace_context = True

    def __init__(self) -> None:
        self.executed: list[Any] = []

    def parameters(self):
        from pydantic import BaseModel

        class _Args(BaseModel):
            x: int = 0

        return _Args

    async def execute(self, args, ctx):
        self.executed.append((args, ctx))
        from primer.workspace.tool import ToolResult

        return ToolResult(output=f"ws({args.x})", metadata={}, truncated=False)


class _FakeAgentSession:
    """Bare-minimum stand-in for :class:`AgentSession`."""

    workspace_id = "ws-1"
    session_id = "sess-1"
    agent_id = "agent-1"
    workspace_tools: list = []

    def __init__(self) -> None:
        self.cached: list[str] = []

    async def cache_output(self, text: str) -> str:
        self.cached.append(text)
        return f"/tmp/cache/{len(self.cached)}.txt"


class TestWorkspaceRouting:
    @pytest.mark.asyncio
    async def test_workspace_tool_listed_with_synthetic_toolset_id(self) -> None:
        ws = _FakeWorkspaceTool()
        sess = _FakeAgentSession()
        mgr = ToolExecutionManager(
            workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
            workspace_session=sess,  # type: ignore[arg-type]
        )
        tools = await mgr.list_tools()
        assert len(tools) == 1
        assert tools[0].id == "workspace__fake_ws_tool"
        assert tools[0].toolset_id == "workspace"

    @pytest.mark.asyncio
    async def test_workspace_tool_dispatch(self) -> None:
        ws = _FakeWorkspaceTool()
        sess = _FakeAgentSession()
        mgr = ToolExecutionManager(
            workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
            workspace_session=sess,  # type: ignore[arg-type]
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="workspace__fake_ws_tool", arguments={"x": 7})
        )
        assert result.output == "ws(7)"
        assert len(ws.executed) == 1

    @pytest.mark.asyncio
    async def test_workspace_tool_metadata_reaches_the_result_part(self) -> None:
        """UX reconcile wave 5: a workspace tool's own ToolResult.metadata
        (grep's match_count/file_count, ...) used to be dropped here -
        the model never needed it, but neither did anything downstream."""
        from primer.workspace.tool import ToolResult

        class _MetaTool(_FakeWorkspaceTool):
            async def execute(self, args, ctx):
                return ToolResult(
                    output="ok", truncated=False,
                    metadata={"match_count": 3, "file_count": 2},
                )

        ws = _MetaTool()
        sess = _FakeAgentSession()
        mgr = ToolExecutionManager(
            workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
            workspace_session=sess,  # type: ignore[arg-type]
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="workspace__fake_ws_tool", arguments={"x": 1})
        )
        assert result.metadata == {"match_count": 3, "file_count": 2}

    @pytest.mark.asyncio
    async def test_workspace_tool_empty_metadata_is_none_not_an_empty_dict(self) -> None:
        """_FakeWorkspaceTool's default ToolResult(metadata={}) - the
        overwhelming majority of tools that never set metadata should
        not persist an empty dict on every single tool_result record."""
        ws = _FakeWorkspaceTool()
        sess = _FakeAgentSession()
        mgr = ToolExecutionManager(
            workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
            workspace_session=sess,  # type: ignore[arg-type]
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="workspace__fake_ws_tool", arguments={"x": 1})
        )
        assert result.metadata is None

    @pytest.mark.asyncio
    async def test_workspace_tool_invalid_args_returns_error_result(self) -> None:
        ws = _FakeWorkspaceTool()
        sess = _FakeAgentSession()
        mgr = ToolExecutionManager(
            workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
            workspace_session=sess,  # type: ignore[arg-type]
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="workspace__fake_ws_tool", arguments={"x": "not_an_int"})
        )
        assert result.error is True
        assert "invalid arguments" in result.output

    @pytest.mark.asyncio
    async def test_workspace_tool_truncation_envelope(self) -> None:
        big = "x" * (60 * 1024)

        class _BigTool(_FakeWorkspaceTool):
            async def execute(self, args, ctx):
                from primer.workspace.tool import ToolResult

                return ToolResult(output=big, metadata={}, truncated=False)

        ws = _BigTool()
        sess = _FakeAgentSession()
        mgr = ToolExecutionManager(
            workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
            workspace_session=sess,  # type: ignore[arg-type]
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="workspace__fake_ws_tool", arguments={"x": 0})
        )
        assert "[the tool succeeded but the output was truncated]" in result.output
        assert sess.cached == [big]

    @pytest.mark.asyncio
    async def test_workspace_tool_under_threshold_passthrough(self) -> None:
        ws = _FakeWorkspaceTool()
        sess = _FakeAgentSession()
        mgr = ToolExecutionManager(
            workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
            workspace_session=sess,  # type: ignore[arg-type]
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="workspace__fake_ws_tool", arguments={"x": 7})
        )
        assert result.output == "ws(7)"
        assert sess.cached == []

    def test_workspace_tools_without_session_rejected(self) -> None:
        ws = _FakeWorkspaceTool()
        with pytest.raises(ConfigError):
            ToolExecutionManager(
                workspace_tools={"fake_ws_tool": ws},  # type: ignore[arg-type]
                workspace_session=None,
            )


# ---- inform sink plumbing -------------------------------------------------


class _CapturingProvider:
    """Toolset provider that records the ``ctx`` it was dispatched with."""

    def __init__(self) -> None:
        self.captured: dict[str, Any] = {}

    def required_role(self, tool_name: str) -> str:
        del tool_name
        return "admin"

    async def list_tools(self, *, principal: str | None = None):
        if False:  # pragma: no cover - makes this an async generator
            yield None

    async def call(self, *, tool_name, arguments, principal=None, ctx=None):
        self.captured["inform"] = getattr(ctx, "inform", "MISSING")
        return ToolCallResult(output="{}", is_error=False)


@pytest.mark.asyncio
async def test_set_inform_sink_passed_into_tool_context() -> None:
    provider = _CapturingProvider()
    mgr = ToolExecutionManager(
        toolset_providers={"misc": provider},  # type: ignore[arg-type]
        chat_id="chat-1",
        initiated_by=PrincipalRef.system(),
    )

    async def _sink(msg: str) -> int:
        return 1

    mgr.set_inform_sink(_sink)

    await mgr._dispatch_toolset(
        ToolCallPart(id="tc1", name="misc__x", arguments={}),
        toolset_id="misc",
        bare_name="x",
        principal=None,
    )
    assert provider.captured["inform"] is _sink


# ---- RBAC invoker-role floor ----------------------------------------------


class TestInvokerRoleFloor:
    """The agent tool-execution path enforces each tool's declared
    ``required_role`` against the run's invoker (``initiated_by``),
    mirroring the MCP dispatch floor. Denial is IN-BAND (``error=True``)
    and the provider handler never runs."""

    @staticmethod
    def _provider() -> _FakeToolsetProvider:
        # ``create_agent`` needs ``user``; ``create_llm_provider`` needs
        # ``admin`` -- the same shape as the reserved system tools.
        return _FakeToolsetProvider(
            toolset_id="system",
            tools=[
                _tool("create_agent", toolset_id="system"),
                _tool("create_llm_provider", toolset_id="system"),
            ],
            roles={
                "create_agent": "user",
                "create_llm_provider": "admin",
            },
        )

    @staticmethod
    def _mgr(provider: _FakeToolsetProvider, invoker) -> ToolExecutionManager:
        return ToolExecutionManager(
            toolset_providers={"system": provider},  # type: ignore[arg-type]
            initiated_by=invoker,
        )

    @pytest.mark.asyncio
    async def test_user_invoker_denied_admin_tool(self) -> None:
        provider = self._provider()
        mgr = self._mgr(
            provider,
            PrincipalRef(
                type="user", id="u", display="u", role="user", source="local",
            ),
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(
                id="c", name="system__create_llm_provider", arguments={},
            )
        )
        assert result.error is True
        assert "requires" in result.output
        assert "admin" in result.output
        assert provider.calls == []  # handler never ran

    @pytest.mark.asyncio
    async def test_user_invoker_allowed_user_tool(self) -> None:
        provider = self._provider()
        mgr = self._mgr(
            provider,
            PrincipalRef(
                type="user", id="u", display="u", role="user", source="local",
            ),
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="system__create_agent", arguments={})
        )
        assert result.error is False
        assert provider.calls == [("create_agent", {}, None)]

    @pytest.mark.asyncio
    async def test_admin_invoker_allowed_admin_tool(self) -> None:
        provider = self._provider()
        mgr = self._mgr(
            provider,
            PrincipalRef(
                type="user", id="a", display="a", role="admin", source="local",
            ),
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(
                id="c", name="system__create_llm_provider", arguments={},
            )
        )
        assert result.error is False
        assert provider.calls == [("create_llm_provider", {}, None)]

    @pytest.mark.asyncio
    async def test_role_less_trigger_invoker_denied_admin_tool(self) -> None:
        """A trigger-type invoker is NOT waved through the floor (security
        review A-20): a fired run runs as its owner, and a trigger-typed ref
        carrying no ``role`` fails closed even for an admin tool."""
        provider = self._provider()
        mgr = self._mgr(
            provider,
            PrincipalRef(
                type="trigger", id="trg-1", display="trg-1",
                role=None, source="internal",
            ),
        )
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(
                id="c", name="system__create_llm_provider", arguments={},
            )
        )
        assert result.error is True
        assert provider.calls == []  # handler never ran

    @pytest.mark.asyncio
    async def test_system_invoker_allowed_admin_tool(self) -> None:
        provider = self._provider()
        mgr = self._mgr(provider, PrincipalRef.system())
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(
                id="c", name="system__create_llm_provider", arguments={},
            )
        )
        assert result.error is False
        assert provider.calls == [("create_llm_provider", {}, None)]

    @pytest.mark.asyncio
    async def test_none_invoker_denies_fail_closed(self) -> None:
        """A manager built with no invoker fails closed: every toolset
        call is denied. Real construction sites therefore thread a real
        PrincipalRef or the system fallback."""
        provider = self._provider()
        mgr = self._mgr(provider, None)
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="system__create_agent", arguments={})
        )
        assert result.error is True
        assert provider.calls == []

    @pytest.mark.asyncio
    async def test_system_fallback_allows_where_none_would_deny(self) -> None:
        """The system fallback the construction sites use in place of a
        None invoker ALLOWS the same call a None invoker denies -- proving
        the threading closes the fail-closed gap without over-denying."""
        provider = self._provider()
        mgr = self._mgr(provider, PrincipalRef.system())
        await mgr.list_tools()
        result = await mgr.execute(
            ToolCallPart(id="c", name="system__create_agent", arguments={})
        )
        assert result.error is False
        assert provider.calls == [("create_agent", {}, None)]


# ---- Regression: user-role floor for real threaded surfaces ---------------


class _SpyOverRealProvider:
    """Wrap a REAL provider so the manager consults its REAL
    ``required_role`` for the floor decision, while observing whether the
    provider ``call`` layer is reached.

    Every ``workspace_ext`` tool yields and needs a live ``AgentSession``,
    so dispatching the genuine handler end-to-end is heavy. What the
    regression turns on is the FLOOR decision, and that reads
    ``required_role`` -- which we delegate to the real provider verbatim.
    A pass therefore proves the real declared role cleared the floor and
    dispatch proceeded to the provider handler layer.
    """

    def __init__(self, real) -> None:
        self._real = real
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    def required_role(self, tool_name: str) -> str:
        return self._real.required_role(tool_name)

    async def list_tools(
        self, *, principal: str | None = None
    ) -> AsyncIterator[Tool]:
        async for t in self._real.list_tools(principal=principal):
            yield t

    async def call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: str | None = None,
        ctx=None,
    ) -> ToolCallResult:
        self.calls.append((tool_name, arguments, principal))
        return ToolCallResult(output=f"reached {tool_name}", is_error=False)


class TestUserRoleFloorRealSurfaces:
    """A ``role="user"`` invoker must be ALLOWED the real ``workspace_ext``
    tools (they declare ``required_role="user"``) and external MCP proxy
    tools (``McpToolsetProvider`` defaults the floor to ``"user"``). Both
    surfaces never declared a role before the RBAC floor existed, so a
    fail-closed ``"admin"`` default would wrongly deny non-admin invokers
    -- the regression this test guards against.
    """

    @staticmethod
    def _real_workspace_ext():
        # The subscribe handler factories only capture ``storage_provider``
        # in a closure; nothing is touched at build time, so a bare stub
        # suffices to assemble the provider and read its declared roles.
        return build_workspace_ext_toolset(storage_provider=object())

    def test_real_workspace_ext_tools_declare_user_role(self) -> None:
        """Every ``workspace_ext`` tool declares ``required_role="user"``;
        an undeclared name still fails closed to ``admin``."""
        provider = self._real_workspace_ext()
        for name in (
            "sleep",
            "watch_files",
            "invoke_graph",
            "subscribe_to_trigger",
            "subscribe_to_channel_event",
        ):
            assert provider.required_role(name) == "user", name
        # The floor still bites for anything undeclared.
        assert provider.required_role("not_a_real_tool") == "admin"

    def test_real_mcp_provider_defaults_floor_to_user(self) -> None:
        """External MCP proxy tools default the floor to ``"user"`` (the
        operator's exposure IS the authorization), not the ABC's
        fail-closed ``"admin"``."""
        cfg = McpConfig(
            transport=TransportType.STDIO,
            config=StdioConfig(command=["echo"]),
        )
        provider = McpToolsetProvider(toolset_id="ext", config=cfg)
        assert provider.required_role("anything") == "user"
        assert provider.required_role("another_external_tool") == "user"

    @pytest.mark.asyncio
    async def test_user_invoker_allowed_real_workspace_ext_tools(self) -> None:
        """Threaded end-to-end: a ``role="user"`` invoker clears the floor
        for the REAL ``workspace_ext`` tools (handler layer reached) while
        the SAME invoker is still denied a genuinely admin tool.

        ``workspace_ext`` tools are only visible when a workspace session
        is bound (they are suppressed from the catalogue on chat), so a
        minimal fake session is threaded to make them dispatchable -- the
        spy's ``call`` ignores the built ``ToolContext``.
        """

        class _FakeSession:
            session_id = "s-1"
            workspace_id = "w-1"

        ws = _SpyOverRealProvider(self._real_workspace_ext())
        # A genuinely admin tool proves the floor still bites.
        system = _FakeToolsetProvider(
            toolset_id="system",
            tools=[_tool("create_llm_provider", toolset_id="system")],
            roles={"create_llm_provider": "admin"},
        )
        mgr = ToolExecutionManager(
            toolset_providers={"workspace_ext": ws, "system": system},  # type: ignore[arg-type]
            workspace_session=_FakeSession(),  # type: ignore[arg-type]
            initiated_by=PrincipalRef(
                type="user", id="u1", display="u1", role="user", source="local",
            ),
        )
        await mgr.list_tools()

        for bare in ("sleep", "watch_files"):
            result = await mgr.execute(
                ToolCallPart(
                    id=f"c-{bare}", name=f"workspace_ext__{bare}", arguments={},
                )
            )
            assert result.error is False, bare  # floor passed, not denied
        # The provider handler layer was reached for both allowed tools.
        assert [c[0] for c in ws.calls] == ["sleep", "watch_files"]

        # Same user invoker, genuinely admin tool -> denied, handler skipped.
        denied = await mgr.execute(
            ToolCallPart(
                id="c-admin", name="system__create_llm_provider", arguments={},
            )
        )
        assert denied.error is True
        assert "admin" in denied.output
        assert system.calls == []


# ---- The unknown-tool suggestion ---------------------------------------------------


class TestUnknownToolSuggestion:
    """The unknown-tool error (``_execute_inner``) names the tool on this
    turn's surface whose bare name (the part after the first ``__``) equals
    the called bare name, so a model that guessed the toolset wrong
    (``system__inform_user``) is pointed at the real tool
    (``misc__inform_user``). The suggestion shapes the error text only and
    never dispatches the guessed tool."""

    @pytest.mark.asyncio
    async def test_an_unknown_tool_names_the_same_bare_name_on_the_surface(self) -> None:
        misc = _FakeToolsetProvider(toolset_id="misc", tools=[_tool("inform_user", toolset_id="misc")])
        mgr = ToolExecutionManager(toolset_providers={"misc": misc}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="system__inform_user", arguments={}))
        message = str(exc.value)
        # The existing text stays the message's start so callers and tests
        # that match it still pass, and the hint joins on the semicolon.
        assert message == (
            "unknown tool 'system__inform_user'; not registered with any toolset or workspace"
            "; did you mean 'misc__inform_user'?"
        )
        assert misc.calls == []

    @pytest.mark.asyncio
    async def test_an_unknown_tool_outside_the_surface_draws_no_suggestion(self) -> None:
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="b__bar", arguments={}))
        assert "did you mean" not in str(exc.value)
        assert a.calls == []

    @pytest.mark.asyncio
    async def test_an_unknown_tool_lists_up_to_three_candidates(self) -> None:
        providers = {
            tid: _FakeToolsetProvider(toolset_id=tid, tools=[_tool("inform_user", toolset_id=tid)])
            for tid in ("a", "b", "c", "d")
        }
        mgr = ToolExecutionManager(toolset_providers=providers, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="e__inform_user", arguments={}))
        message = str(exc.value)
        assert "; did you mean 'a__inform_user', 'b__inform_user', 'c__inform_user'?" in message
        assert "d__inform_user" not in message

    @pytest.mark.asyncio
    async def test_an_unknown_tool_with_no_candidate_keeps_the_existing_message(self) -> None:
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("foo", toolset_id="a")])
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="zz__totally_different", arguments={}))
        assert str(exc.value) == (
            "unknown tool 'zz__totally_different'; not registered with any toolset or workspace"
        )

    @pytest.mark.asyncio
    async def test_a_tool_outside_the_agents_tools_list_is_never_suggested(self) -> None:
        # a__bar sits in the routing table but not in the agent's tools
        # list (the dispatch gate refuses it after the raise): the hint
        # must not name it, by bare-name match or by difflib.
        a = _FakeToolsetProvider(
            toolset_id="a", tools=[_tool("foo", toolset_id="a"), _tool("bar", toolset_id="a")],
        )
        mgr = ToolExecutionManager(
            toolset_providers={"a": a}, tools=["a__foo"],
            initiated_by=PrincipalRef.system(),
        )  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="z__bar", arguments={}))
        assert "did you mean" not in str(exc.value)
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c2", name="a__ba", arguments={}))
        assert "did you mean" not in str(exc.value)
        assert a.calls == []
        # The registered sibling stays a candidate.
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c3", name="z__foo", arguments={}))
        assert str(exc.value).endswith("; did you mean 'a__foo'?")

    @pytest.mark.asyncio
    async def test_a_tool_the_run_role_cannot_reach_is_never_suggested(self) -> None:
        # An admin-only tool on a user-role run: the dispatch role floor
        # would deny it, so the hint must not name it; the user-floor
        # sibling does.
        a = _FakeToolsetProvider(
            toolset_id="a",
            tools=[_tool("inform_user", toolset_id="a"), _tool("secret", toolset_id="a")],
            roles={"inform_user": "user", "secret": "admin"},
        )
        mgr = ToolExecutionManager(
            toolset_providers={"a": a},
            initiated_by=PrincipalRef(type="user", id="u1", display="u1", role="user", source="local"),
        )  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="z__secret", arguments={}))
        assert "did you mean" not in str(exc.value)
        assert a.calls == []
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c2", name="z__inform_user", arguments={}))
        assert str(exc.value).endswith("; did you mean 'a__inform_user'?")

    @pytest.mark.asyncio
    async def test_a_routing_key_without_the_separator_is_skipped_not_crashed(self) -> None:
        # A table key without the scope separator carries no bare name: the
        # hint skips it (an IndexError here would turn the error path into a
        # crash) and the real sibling is still named.
        misc = _FakeToolsetProvider(toolset_id="misc", tools=[_tool("inform_user", toolset_id="misc")])
        mgr = ToolExecutionManager(toolset_providers={"misc": misc}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        mgr._tool_to_toolset["inform_user"] = ("misc", "inform_user")
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="system__inform_user", arguments={}))
        assert str(exc.value) == (
            "unknown tool 'system__inform_user'; not registered with any toolset or workspace"
            "; did you mean 'misc__inform_user'?"
        )

    @pytest.mark.asyncio
    async def test_an_unknown_tool_close_to_a_surface_tool_is_suggested_once(self) -> None:
        misc = _FakeToolsetProvider(toolset_id="misc", tools=[_tool("inform_user", toolset_id="misc")])
        mgr = ToolExecutionManager(toolset_providers={"misc": misc}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="misc__inform_usr", arguments={}))
        message = str(exc.value)
        # No bare-name match (inform_usr is not on the surface): the close
        # full-name match carries the hint, at most once, and is not dispatched.
        assert message == (
            "unknown tool 'misc__inform_usr'; not registered with any toolset or workspace"
            "; did you mean 'misc__inform_user'?"
        )
        assert misc.calls == []

    @pytest.mark.asyncio
    async def test_a_provider_without_a_role_floor_keeps_the_plain_error(self) -> None:
        # A structural provider that predates required_role (as in the
        # chat-suppression fakes): the hint skips its tools - fail closed,
        # never suggest a tool whose role cannot be read - and the unknown-
        # tool error stays the original text instead of becoming an
        # AttributeError.
        class _NoRoleProvider:
            def __init__(self, *, toolset_id: str, tools: list[Tool]) -> None:
                self._toolset_id = toolset_id
                self._tools = tools

            async def list_tools(
                self, *, principal: str | None = None
            ) -> AsyncIterator[Tool]:
                for t in self._tools:
                    yield t

            async def call(self, *, tool_name: str, arguments: dict[str, Any],
                           principal: str | None = None, ctx=None) -> ToolCallResult:
                return ToolCallResult(output="{}", is_error=False)

        provider = _NoRoleProvider(toolset_id="misc", tools=[_tool("inform_user", toolset_id="misc")])
        mgr = ToolExecutionManager(toolset_providers={"misc": provider}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="system__inform_user", arguments={}))
        assert str(exc.value) == (
            "unknown tool 'system__inform_user'; not registered with any toolset or workspace"
        )

    @pytest.mark.asyncio
    async def test_a_hint_failure_keeps_the_plain_error(self) -> None:
        # The hint decorates the error: whatever raises inside its computation
        # (here the role floor) fails closed to no hint and the original
        # UnsupportedContentError is raised unchanged.
        a = _FakeToolsetProvider(toolset_id="a", tools=[_tool("inform_user", toolset_id="a")])

        def _boom(bare: str) -> str:
            raise RuntimeError("the floor blew up")

        a.required_role = _boom  # type: ignore[method-assign]
        mgr = ToolExecutionManager(toolset_providers={"a": a}, initiated_by=PrincipalRef.system())  # type: ignore[arg-type]
        await mgr.list_tools()
        with pytest.raises(UnsupportedContentError) as exc:
            await mgr.execute(ToolCallPart(id="c", name="z__inform_user", arguments={}))
        assert str(exc.value) == (
            "unknown tool 'z__inform_user'; not registered with any toolset or workspace"
        )
        assert a.calls == []
