"""The engine detaches the waits that can run in the background; the blocking kinds keep parking.

Every wait except ``system__ask_user``, an approval gate (``tool_name == "_approval"``), a client tool
(``EXTERNAL_PARK_TOOL_NAME``) and any call made inside a graph node returns at once: ``_execute`` catches the
``YieldToWorker``, ``is_detachable`` decides, a detachable one becomes a ``SessionWait`` and an immediate
``wait_call_result`` answer; the rest re-raise and park. ``workspace_ext__invoke_graph`` is NOT converted.

The workspace_ext kinds run through the manager with their REAL handlers; wait_for_event with its real handler;
canvas_wait with the tool's own yield shape; the MCP-task and Python-toolset kinds are stubs mirroring the real
providers' stamp-and-raise.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from primer.agent.external_tools import EXTERNAL_PARK_TOOL_NAME
from primer.agent.tool_manager import ToolExecutionManager
from primer.agent.wait_detach import is_detachable
from primer.graph._node_identity import (
    reset_current_graph_node_id,
    set_current_graph_node_id,
)
from primer.model.chat import Tool, ToolCallPart, ToolCallResult
from primer.model.principal import PrincipalRef
from primer.model.session_wait import SessionWait
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded, YieldToWorker
from primer.session.waits import list_waits
from primer.toolset.events_wait import _WaitForEventArgs, make_wait_for_event_handler
from primer.toolset.internal import InternalToolsetProvider
from primer.toolset.workspace_ext import build_workspace_ext_toolset
from tests.conftest import _FakeStorageProvider

SESSION_ID = "ses-wait-t2"
WORKSPACE_ID = "ws-wait-t2"


class _Registry:
    """The provider registry's face the manager reads storage through."""

    def __init__(self, sp: Any) -> None:
        self.storage_provider = sp


@pytest.fixture
def sp() -> _FakeStorageProvider:
    return _FakeStorageProvider()


def _manager(
    toolset_providers: dict[str, Any], sp: _FakeStorageProvider, by: PrincipalRef = PrincipalRef.system(),
) -> ToolExecutionManager:
    return ToolExecutionManager(
        toolset_providers=toolset_providers,
        initiated_by=by,
        workspace_session=SimpleNamespace(
            session_id=SESSION_ID, workspace_id=WORKSPACE_ID, agent_id="ag-wait-t2",
        ),
        provider_registry=_Registry(sp),
    )


async def _seed_session_row(sp: _FakeStorageProvider) -> None:
    """The session row the subscribe handlers' park refusal reads."""
    from primer.model.workspace_session import AgentSessionBinding

    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=SESSION_ID, workspace_id=WORKSPACE_ID, status=SessionStatus.WAITING,
        turn_status="idle", created_at=datetime.now(UTC),
        binding=AgentSessionBinding(agent_id="ag-wait-t2"),
    ))


def _call(name: str, arguments: dict[str, Any] | None = None) -> ToolCallPart:
    return ToolCallPart(id=f"call-{uuid4().hex[:8]}", name=name, arguments=arguments or {})


async def _waits(sp: _FakeStorageProvider) -> list[SessionWait]:
    return await list_waits(sp, session_id=SESSION_ID, state=None)


class _StubProvider:
    """A provider for the plan's stub kinds: it declares its tool, and its
    call raises the given park or answers the given result. The
    stamp-and-raise it performs is the piece the real providers do
    (internal.py, mcp.py, python_runner/provider.py) and the piece under
    test here."""

    def __init__(self, toolset_id: str, tool_id: str, *, raise_yield: YieldToWorker | None = None,
                 result: ToolCallResult | None = None, first_park: YieldToWorker | None = None):
        self._toolset_id = toolset_id
        self._tool_id = tool_id
        self._raise = raise_yield
        self._result = result
        self._first_park = first_park
        self.calls = 0

    async def list_tools(self, *, principal: str | None = None):
        yield Tool(
            id=self._tool_id, description="stub", toolset_id=self._toolset_id,
            args_schema={"type": "object", "additionalProperties": True},
        )

    def required_role(self, tool_name: str) -> str:
        return "admin"

    async def call(self, *, tool_name: str, arguments: dict[str, Any], principal: str | None = None, ctx=None):
        self.calls += 1
        if self._first_park is not None and self.calls == 1:
            raise self._first_park
        if self._raise is not None:
            raise self._raise
        return self._result if self._result is not None else ToolCallResult(output="ok")


def _detached(result: Any) -> dict:
    """The wait_call_result shape a detached call answers with."""
    assert result.error is False
    body = json.loads(result.output)
    assert body["waiting"] is True and body["wait_id"].startswith("wait-") and body["on"]
    assert "carry on or end your turn" in body["note"]
    return body


# --- the converted kinds -----------------------------------------


@pytest.mark.asyncio
async def test_wait_for_event_detaches(sp: _FakeStorageProvider) -> None:
    """The real wait_for_event handler yields; the engine detaches it."""
    from primer.toolset._describe import make_tool

    handler = make_wait_for_event_handler(sp)
    tool = make_tool(
        id="wait_for_event", toolset_id="system",
        yields=True, args_schema=_WaitForEventArgs.model_json_schema(),
    )
    manager = _manager({"system": InternalToolsetProvider("system", {"wait_for_event": (tool, handler)})}, sp)
    call = _call("system__wait_for_event", {"event_types": ["probe.kind"], "fields": [{"path": "session_id", "value": "ses-9"}]})
    result = await manager.execute(call)
    assert _detached(result)["on"] == "probe.kind where session_id is ses-9"
    waits = await _waits(sp)
    assert len(waits) == 1
    assert waits[0].tool_name == "wait_for_event"
    assert waits[0].state == "waiting"
    assert waits[0].tool_call_id == call.id, "the wait carries the call it answers"


@pytest.mark.asyncio
async def test_subscribe_to_trigger_detaches(sp: _FakeStorageProvider) -> None:
    """The real subscribe_to_trigger handler yields; the engine detaches it."""
    from primer.model.trigger import DelayedTriggerConfig, Trigger

    await _seed_session_row(sp)
    await sp.get_storage(Trigger).create(Trigger(
        id="tr-detach-1", slug="detach-1", name="Detach",
        config=DelayedTriggerConfig(fire_at=datetime.now(UTC)), created_at=datetime.now(UTC),
    ))
    provider = build_workspace_ext_toolset(storage_provider=sp)
    manager = _manager({provider._toolset_id: provider}, sp)
    result = await manager.execute(_call("workspace_ext__subscribe_to_trigger", {"trigger_id": "tr-detach-1"}))
    assert _detached(result)["on"] == "Detach"
    waits = await _waits(sp)
    assert len(waits) == 1 and waits[0].tool_name == "subscribe_to_trigger"


@pytest.mark.asyncio
async def test_subscribe_to_channel_event_detaches(sp: _FakeStorageProvider) -> None:
    """The channel-event subscribe tool detaches the same way."""
    from primer.model.trigger import ChannelTriggerConfig, Trigger

    await _seed_session_row(sp)
    await sp.get_storage(Trigger).create(Trigger(
        id="tr-detach-2", slug="detach-2", name="Detach channel",
        config=ChannelTriggerConfig(provider_id="cp-1"), created_at=datetime.now(UTC),
    ))
    provider = build_workspace_ext_toolset(storage_provider=sp)
    manager = _manager({provider._toolset_id: provider}, sp)
    result = await manager.execute(_call("workspace_ext__subscribe_to_channel_event", {"trigger_id": "tr-detach-2"}))
    _detached(result)
    waits = await _waits(sp)
    assert len(waits) == 1 and waits[0].tool_name == "subscribe_to_channel_event"


def _wait_for_event_provider(sp: _FakeStorageProvider) -> InternalToolsetProvider:
    from primer.toolset._describe import make_tool

    row = make_tool(id="wait_for_event", toolset_id="system", yields=True, args_schema=_WaitForEventArgs.model_json_schema())
    return InternalToolsetProvider("system", {"wait_for_event": (row, make_wait_for_event_handler(sp))})


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["wait_for_event", "subscribe_to_trigger", "subscribe_to_channel_event"])
async def test_a_cancelled_wait_leaves_no_subscription_behind(sp: _FakeStorageProvider, tool: str) -> None:
    """Each of these tools writes a row that matches events or fires; cancelling the wait removes it."""
    from primer.model.event import EventSubscription
    from primer.model.storage import OffsetPage
    from primer.model.trigger import ChannelTriggerConfig, DelayedTriggerConfig, Subscription, Trigger
    from primer.session.waits import cancel_wait

    await _seed_session_row(sp)
    now = datetime.now(UTC)
    config = ChannelTriggerConfig(provider_id="cp-1") if tool == "subscribe_to_channel_event" else DelayedTriggerConfig(fire_at=now)
    await sp.get_storage(Trigger).create(Trigger(id="tr-cancel", slug="cancel", name="Cancel", config=config, created_at=now))
    if tool == "wait_for_event":
        provider = _wait_for_event_provider(sp)
        name, arguments, written = "system__wait_for_event", {"event_types": ["probe.kind"]}, EventSubscription
    else:
        provider = build_workspace_ext_toolset(storage_provider=sp)
        name, arguments, written = f"workspace_ext__{tool}", {"trigger_id": "tr-cancel"}, Subscription
    manager = _manager({provider._toolset_id: provider}, sp)
    wait_id = _detached(await manager.execute(_call(name, arguments)))["wait_id"]
    assert (await sp.get_storage(written).list(OffsetPage(length=10))).items

    await cancel_wait(sp, session_id=SESSION_ID, wait_id=wait_id)

    assert (await sp.get_storage(written).list(OffsetPage(length=10))).items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [None, "page-1"])
async def test_a_wait_remembers_as_whom_a_pages_run_made_it(sp: _FakeStorageProvider, page: str | None) -> None:
    by = PrincipalRef(type="user", id="ada", display="Ada", role="admin", source="local", user_id="ada", artifact_id=page)
    manager = _manager({"system": _wait_for_event_provider(sp)}, sp, by)

    _detached(await manager.execute(_call("system__wait_for_event", {"event_types": ["probe.kind"]})))

    [wait] = await _waits(sp)
    assert wait.page_run_as == (by if page else None)


@pytest.mark.asyncio
async def test_a_process_that_only_built_the_wait_tool_still_removes_a_cancelled_waits_subscription(
    sp: _FakeStorageProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from primer.model.event import EventSubscription
    from primer.model.storage import OffsetPage
    from primer.session.waits import cancel_wait
    from primer.toolset import events_wait

    await _seed_session_row(sp)
    provider = _wait_for_event_provider(sp)
    call = _call("system__wait_for_event", {"event_types": ["probe.kind"]})
    wait_id = _detached(await _manager({provider._toolset_id: provider}, sp).execute(call))["wait_id"]

    # A restart: the new process builds the toolset, and the cancel arrives before any call to the tool.
    monkeypatch.setattr(events_wait, "_storage_provider", None)
    _wait_for_event_provider(sp)
    await cancel_wait(sp, session_id=SESSION_ID, wait_id=wait_id)

    assert (await sp.get_storage(EventSubscription).list(OffsetPage(length=10))).items == []


@pytest.mark.asyncio
async def test_watch_files_detaches(sp: _FakeStorageProvider) -> None:
    """The real watch_files handler yields; the engine detaches it."""
    provider = build_workspace_ext_toolset(storage_provider=sp)
    manager = _manager({provider._toolset_id: provider}, sp)
    result = await manager.execute(_call("workspace_ext__watch_files", {"paths": ["notes.md"]}))
    _detached(result)
    waits = await _waits(sp)
    assert len(waits) == 1 and waits[0].tool_name == "watch_files"


@pytest.mark.asyncio
async def test_canvas_wait_detaches(sp: _FakeStorageProvider) -> None:
    """canvas_wait detaches like every converted kind. The stub raises the
    tool's own yield shape (its real handler needs a canvas drawn on the
    session first; the kind's coverage is the engine's decision on that
    yield)."""
    provider = _StubProvider(
        "canvas", "canvas_wait",
        raise_yield=YieldToWorker(
            Yielded(tool_name="canvas_wait", event_key=f"canvaswait:{SESSION_ID}:call-1",
                    timeout=3600.0, resume_metadata={}),
            tool_call_id="call-1",
        ),
    )
    manager = _manager({"canvas": provider}, sp)
    result = await manager.execute(_call("canvas__canvas_wait", {}))
    _detached(result)
    waits = await _waits(sp)
    assert len(waits) == 1 and waits[0].tool_name == "canvas_wait"


@pytest.mark.asyncio
async def test_an_mcp_task_stub_detaches(sp: _FakeStorageProvider) -> None:
    """The MCP provider's long-task park (mcp.py's stamp-and-raise shape) detaches."""
    provider = _StubProvider(
        "mcp-stub", "long_task",
        raise_yield=YieldToWorker(
            Yielded(tool_name="mcp__long_task", event_key=f"mcp_task:{SESSION_ID}:call-1",
                    timeout=300.0, resume_metadata={"task_id": "t-1"}),
            tool_call_id="call-1",
        ),
    )
    manager = _manager({"mcp-stub": provider}, sp)
    result = await manager.execute(_call("mcp-stub__long_task", {}))
    _detached(result)
    waits = await _waits(sp)
    assert len(waits) == 1 and waits[0].tool_name == "mcp__long_task"


@pytest.mark.asyncio
async def test_a_python_yielding_tool_stub_detaches(sp: _FakeStorageProvider) -> None:
    """The Python-toolset provider's yield (python_runner/provider.py's shape) detaches."""
    provider = _StubProvider(
        "py-stub", "my_yielding_tool",
        raise_yield=YieldToWorker(
            Yielded(tool_name="my_yielding_tool", event_key=f"python:{SESSION_ID}:call-1",
                    timeout=60.0, resume_metadata={}),
            tool_call_id="call-1",
        ),
    )
    manager = _manager({"py-stub": provider}, sp)
    result = await manager.execute(_call("py-stub__my_yielding_tool", {}))
    _detached(result)
    waits = await _waits(sp)
    assert len(waits) == 1 and waits[0].tool_name == "my_yielding_tool"


# --- what stays as it was ----------------------------------------------------


@pytest.mark.asyncio
async def test_invoke_graph_is_unchanged(sp: _FakeStorageProvider) -> None:
    """invoke_graph is not a yield - the child graph runs
    inside the caller's turn - so the engine leaves it exactly as it was:
    the tool's own result, and no wait stored."""
    provider = _StubProvider("workspace_ext", "invoke_graph", result=ToolCallResult(output="the graph's answer"))
    manager = _manager({"workspace_ext": provider}, sp)
    result = await manager.execute(_call("workspace_ext__invoke_graph", {"graph_id": "g-1"}))
    assert result.output == "the graph's answer" and result.error is False
    assert await _waits(sp) == []


@pytest.mark.asyncio
async def test_ask_user_still_parks(sp: _FakeStorageProvider) -> None:
    """ask_user waits on the person in the conversation: it keeps parking."""
    provider = _StubProvider(
        "system", "ask_user",
        raise_yield=YieldToWorker(
            Yielded(tool_name="ask_user", event_key=f"ask_user:{SESSION_ID}:call-1",
                    timeout=3600.0, resume_metadata={}),
            tool_call_id="call-1",
        ),
    )
    manager = _manager({"system": provider}, sp)
    with pytest.raises(YieldToWorker):
        await manager.execute(_call("system__ask_user", {"question": "which?"}))
    assert await _waits(sp) == []


@pytest.mark.asyncio
async def test_an_approval_still_parks(sp: _FakeStorageProvider) -> None:
    """The approval gate's park (tool_name '_approval') keeps parking."""
    provider = _StubProvider(
        "some-toolset", "risky_tool",
        raise_yield=YieldToWorker(
            Yielded(tool_name="_approval", event_key=f"tool_approval:{SESSION_ID}:call-1",
                    timeout=600.0, resume_metadata={}),
            tool_call_id="call-1",
        ),
    )
    manager = _manager({"some-toolset": provider}, sp)
    with pytest.raises(YieldToWorker):
        await manager.execute(_call("some-toolset__risky_tool", {}))
    assert await _waits(sp) == []


@pytest.mark.asyncio
async def test_a_client_tool_still_parks(sp: _FakeStorageProvider) -> None:
    """A client tool (the console runs it and answers in
    seconds) stays blocking."""
    provider = _StubProvider(
        "client", "client_tool",
        raise_yield=YieldToWorker(
            Yielded(tool_name=EXTERNAL_PARK_TOOL_NAME, event_key=f"external:{SESSION_ID}:call-1",
                    timeout=120.0, resume_metadata={}),
            tool_call_id="call-1",
        ),
    )
    manager = _manager({"client": provider}, sp)
    with pytest.raises(YieldToWorker):
        await manager.execute(_call("client__client_tool", {}))
    assert await _waits(sp) == []


@pytest.mark.asyncio
async def test_a_call_inside_a_graph_node_still_parks(sp: _FakeStorageProvider) -> None:
    """A graph node has no conversation to keep free - inside a
    node even a converted kind parks as today."""
    entered = set_current_graph_node_id("node-1")
    try:
        provider = _StubProvider(
            "system", "wait_for_event",
            raise_yield=YieldToWorker(
                Yielded(tool_name="wait_for_event", event_key="probe.kind",
                        timeout=60.0, resume_metadata={}),
                tool_call_id="call-1",
            ),
        )
        manager = _manager({"system": provider}, sp)
        with pytest.raises(YieldToWorker):
            await manager.execute(_call("system__wait_for_event", {"event_types": ["probe.kind"]}))
        assert await _waits(sp) == []
    finally:
        reset_current_graph_node_id(entered)


@pytest.mark.asyncio
async def test_a_gated_wait_parks_for_approval_then_detaches_after_it(sp: _FakeStorageProvider) -> None:
    """A converted tool behind an approval gate parks for the
    approval first; after the approval the resumed call detaches (the gate
    and the bypass itself are existing machinery; what matters here is the
    resumed call's answer)."""
    provider = _StubProvider(
        "some-toolset", "gated_tool",
        first_park=YieldToWorker(
            Yielded(tool_name="_approval", event_key=f"tool_approval:{SESSION_ID}:call-9",
                    timeout=600.0, resume_metadata={}),
            tool_call_id="call-9",
        ),
    )
    # The resumed call detaches: the second call yields the tool's own wait.
    provider._raise = YieldToWorker(
        Yielded(tool_name="gated_tool", event_key="probe.gated", timeout=60.0, resume_metadata={}),
        tool_call_id="call-9",
    )
    manager = _manager({"some-toolset": provider}, sp)
    gated = _call("some-toolset__gated_tool", {})
    with pytest.raises(YieldToWorker):
        await manager.execute(gated, bypass_approval=False)
    assert await _waits(sp) == []
    result = await manager.execute(gated, bypass_approval=True)
    _detached(result)
    waits = await _waits(sp)
    assert len(waits) == 1 and waits[0].tool_name == "gated_tool"


# --- the decision function itself --------------------------------------------


def test_is_detachable_reads_the_rules() -> None:
    """The decision, spelled out: a node call, a person-asking park, an
    approval and a client tool park; everything else detaches."""
    def _y(tool_name: str, key: str) -> Yielded:
        return Yielded(tool_name=tool_name, event_key=key)

    assert is_detachable(_y("wait_for_event", "probe.kind"), node_id=None) is True
    assert is_detachable(_y("wait_for_event", "probe.kind"), node_id="node-1") is False
    assert is_detachable(_y("ask_user", f"ask_user:{SESSION_ID}:c"), node_id=None) is False
    assert is_detachable(_y("anything", f"tool_approval:{SESSION_ID}:c"), node_id=None) is False
    assert is_detachable(_y("_approval", f"tool_approval:{SESSION_ID}:c"), node_id=None) is False
    assert is_detachable(_y(EXTERNAL_PARK_TOOL_NAME, f"external:{SESSION_ID}:c"), node_id=None) is False
