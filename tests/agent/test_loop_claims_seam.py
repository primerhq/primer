"""``run_agent_turn``'s claims-seam ignition (Phase 3 stage 7a, 01a0518b,
7a gate verdict item 5) - direct tests for the ACTUAL routing gate
(``_dispatch_tool_calls``) and ``_dispatch_as_claims``' own body.

Every existing park test across this arc hand-raises ``ToolWaitPark``
directly (a fake LLM/executor layer raising it, or the exception
constructed by hand) - the gate condition itself
(``tool_calls_as_claims_enabled and resolve_scoped_call is not None``,
further gated on the batch having at least one CLAIMABLE call) and
``_dispatch_as_claims``' own per-call contract (barrier-once,
resolver-for-every-call, scoped notifying-result ids) had never
actually been exercised through the real code that implements them.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from primer.agent.job_plan import CallTraits
from primer.agent.loop import _dispatch_as_claims, _dispatch_tool_calls
from primer.agent.tool_manager import ToolExecutionManager
from primer.graph._node_identity import reset_current_graph_node_id, set_current_graph_node_id
from primer.model.chat import Tool, ToolCallPart, ToolResultPart
from primer.model.yield_ import ToolWaitPark


# By call name. A call with any other name starts an agent: two of them run together, so their round becomes jobs.
_AGENT = CallTraits(lane="main", read_only=False, starts_agent=True)
_TRAITS = {
    "exec": CallTraits(lane="main", read_only=False, starts_agent=False),
    "read": CallTraits(lane="main", read_only=True, starts_agent=False),
    "fetch": CallTraits(lane=None, read_only=True, starts_agent=False),
}


class _FakeToolManager:
    def __init__(
        self, *, notifying_names: frozenset = frozenset(),
        task_claim_unsafe_names: frozenset = frozenset(), client_side_names: frozenset = frozenset(),
    ) -> None:
        self._notifying_names = notifying_names
        self._task_claim_unsafe_names = task_claim_unsafe_names
        self._client_side_names = client_side_names
        self.executed: list[str] = []
        self.delivered: list[str] = []

    def is_notifying(self, name: str) -> bool:
        return name in self._notifying_names

    async def is_task_claim_safe(self, call: ToolCallPart) -> bool:
        return call.name not in self._task_claim_unsafe_names

    async def is_client_side(self, call: ToolCallPart) -> bool:
        return call.name in self._client_side_names

    async def call_traits(self, call: ToolCallPart) -> CallTraits:
        return _TRAITS.get(call.name, _AGENT)

    async def is_parallel_safe(self, call: ToolCallPart) -> bool:
        return _TRAITS.get(call.name, _AGENT).read_only

    async def deliver_notifying(self, call: ToolCallPart, *, principal):
        self.delivered.append(call.id)
        return ToolResultPart(id=call.id, output=f"notified {call.name}", error=False)

    async def execute(self, call: ToolCallPart, *, principal):
        self.executed.append(call.id)
        return ToolResultPart(id=call.id, output=f"executed {call.name}", error=False)


def _resolver(mapping: dict[str, tuple[str, int]]):
    def _resolve(raw_id: str) -> tuple[str, int]:
        return mapping[raw_id]
    return _resolve


def _call(id_: str, name: str = "tool") -> ToolCallPart:
    return ToolCallPart(id=id_, name=name, arguments={})


@pytest.mark.asyncio
async def test_real_manager_classifies_yielding_and_ordinary_calls() -> None:
    manager = object.__new__(ToolExecutionManager)
    manager._catalogue = []  # noqa: SLF001
    manager._descriptors = {  # noqa: SLF001
        "system__ask_user": Tool(
            id="ask_user", toolset_id="system", description="ask",
            args_schema={}, yields=True,
        ),
        "system__read": Tool(
            id="read", toolset_id="system", description="read",
            args_schema={}, yields=False,
        ),
    }
    manager._approval_resolver = None  # noqa: SLF001

    assert not await manager.is_task_claim_safe(_call("ask", "system__ask_user"))
    assert await manager.is_task_claim_safe(_call("read", "system__read"))


@pytest.mark.asyncio
async def test_real_manager_knows_the_calls_the_caller_answers() -> None:
    manager = object.__new__(ToolExecutionManager)
    wrapped = ToolCallPart(id="w", name="system__call_tool", arguments={"tool": "external__pick", "arguments": {}})

    assert await manager.is_client_side(_call("e", "external__pick"))
    assert await manager.is_client_side(wrapped), "looked through call_tool"
    assert not await manager.is_client_side(_call("ask", "system__ask_user"))


@pytest.mark.asyncio
async def test_real_manager_keeps_approval_policy_call_classic() -> None:
    class _ApprovalResolver:
        async def find(self, **_kwargs):
            return SimpleNamespace(enabled=True)

    manager = object.__new__(ToolExecutionManager)
    manager._catalogue = []  # noqa: SLF001
    manager._descriptors = {  # noqa: SLF001
        "system__write": Tool(
            id="write", toolset_id="system", description="write",
            args_schema={}, yields=False,
        ),
    }
    manager._workspace_scoped = {}  # noqa: SLF001
    manager._tool_to_toolset = {"system__write": ("system", "write")}  # noqa: SLF001
    manager._approval_resolver = _ApprovalResolver()  # noqa: SLF001

    assert not await manager.is_task_claim_safe(_call("write", "system__write"))


# ===========================================================================
# _dispatch_tool_calls - the routing gate itself
# ===========================================================================


@pytest.mark.asyncio
async def test_routing_falls_through_when_flag_off() -> None:
    """Flag off -> classic in-process dispatch, regardless of resolver."""
    tm = _FakeToolManager()
    result = await _dispatch_tool_calls(
        [_call("c1")], tool_manager=tm, principal=None, actions_out=[],
        tool_calls_as_claims_enabled=False,
        resolve_scoped_call=_resolver({"c1": ("x:tool:0:1", 1)}),
    )
    assert tm.executed == ["c1"]
    assert result and result[0].role == "tool"


@pytest.mark.asyncio
async def test_routing_falls_through_when_resolver_none() -> None:
    """Flag on but resolver None -> classic in-process dispatch (the gate
    is an AND of both, per run_agent_turn's own resolve_scoped_call
    docstring: "a NON-None resolver is required... even when
    tool_calls_as_claims_enabled is True")."""
    tm = _FakeToolManager()
    result = await _dispatch_tool_calls(
        [_call("c1")], tool_manager=tm, principal=None, actions_out=[],
        tool_calls_as_claims_enabled=True, resolve_scoped_call=None,
    )
    assert tm.executed == ["c1"]
    assert result and result[0].role == "tool"


@pytest.mark.asyncio
async def test_routing_falls_through_when_batch_is_entirely_notifying() -> None:
    """Flag+resolver both set, but the batch has NO claimable call once
    partitioned - nothing to park ON, so the classic path handles it
    inline (see _dispatch_tool_calls' own docstring)."""
    tm = _FakeToolManager(notifying_names=frozenset({"notify"}))
    result = await _dispatch_tool_calls(
        [_call("c1", name="notify")], tool_manager=tm, principal=None,
        actions_out=[], tool_calls_as_claims_enabled=True,
        resolve_scoped_call=_resolver({"c1": ("x:tool:0:1", 1)}),
    )
    assert tm.delivered == ["c1"]
    assert tm.executed == []
    assert result and result[0].role == "tool"


@pytest.mark.asyncio
async def test_routing_fires_claims_path_with_flag_and_resolver_and_two_calls_that_overlap() -> None:
    tm = _FakeToolManager()
    with pytest.raises(ToolWaitPark):
        await _dispatch_tool_calls(
            [_call("c1"), _call("c2")], tool_manager=tm, principal=None, actions_out=[],
            tool_calls_as_claims_enabled=True,
            resolve_scoped_call=_resolver({"c1": ("x:tool:0:1", 1), "c2": ("x:tool:0:2", 2)}),
        )
    # Never reaches the classic in-process execute path.
    assert tm.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names",
    [["tool"], ["exec", "exec"], ["read", "read", "read"], ["exec", "read"]],
    ids=["one call", "two commands in order", "reads only", "a command then a read"],
)
async def test_a_round_that_gains_nothing_from_jobs_stays_in_the_turn(names: list[str]) -> None:
    tm = _FakeToolManager()
    calls = [_call(f"c{i}", name=name) for i, name in enumerate(names)]
    result = await _dispatch_tool_calls(
        calls, tool_manager=tm, principal=None, actions_out=[], tool_calls_as_claims_enabled=True,
        resolve_scoped_call=_resolver({c.id: (f"x:tool:0:{i}", i) for i, c in enumerate(calls)}),
    )
    assert sorted(tm.executed) == sorted(c.id for c in calls)
    assert [p.id for p in result[0].parts] == [c.id for c in calls]


@pytest.mark.asyncio
async def test_with_the_switch_on_a_round_of_reads_runs_side_by_side() -> None:
    running: list[str] = []
    both_running = asyncio.Event()

    class _Overlapping(_FakeToolManager):
        async def execute(self, call: ToolCallPart, *, principal):
            running.append(call.id)
            if len(running) == 2:
                both_running.set()
            await asyncio.wait_for(both_running.wait(), 2.0)   # a serial loop would time out here
            return await super().execute(call, principal=principal)

    tm = _Overlapping()
    await _dispatch_tool_calls(
        [_call("c1", name="read"), _call("c2", name="read")], tool_manager=tm, principal=None, actions_out=[],
        tool_calls_as_claims_enabled=True,
        resolve_scoped_call=_resolver({"c1": ("x:tool:0:1", 1), "c2": ("x:tool:0:2", 2)}),
    )
    assert sorted(tm.executed) == ["c1", "c2"]


@pytest.mark.asyncio
async def test_the_park_carries_the_order_and_the_calls_that_may_run_again() -> None:
    tm = _FakeToolManager()
    calls = [_call("a1"), _call("a2"), _call("x", name="exec"), _call("f", name="fetch")]
    with pytest.raises(ToolWaitPark) as excinfo:
        await _dispatch_tool_calls(
            calls, tool_manager=tm, principal=None, actions_out=[], tool_calls_as_claims_enabled=True,
            resolve_scoped_call=_resolver({c.id: (f"s:{c.id}", i) for i, c in enumerate(calls)}),
        )
    assert excinfo.value.after == {"s:x": ["s:a1", "s:a2"]}
    assert excinfo.value.repeatable == {"s:f"}


async def _two_questions(tm: _FakeToolManager, name: str = "ask_user"):
    """A round of two calls that would run together."""
    return await _dispatch_tool_calls(
        [_call("c1", name=name), _call("c2", name=name)], tool_manager=tm, principal=None,
        actions_out=[], tool_calls_as_claims_enabled=True,
        resolve_scoped_call=_resolver({"c1": ("x:tool:0:1", 1), "c2": ("x:tool:0:2", 2)}),
    )


@pytest.mark.asyncio
async def test_a_round_with_calls_that_may_wait_becomes_jobs() -> None:
    tm = _FakeToolManager(task_claim_unsafe_names=frozenset({"ask_user"}))
    with pytest.raises(ToolWaitPark):
        await _two_questions(tm)
    assert tm.executed == []


@pytest.mark.asyncio
async def test_inside_a_graph_node_a_round_with_calls_that_may_wait_stays_in_the_turn() -> None:
    """A graph node's job cannot wait yet: the runner builds a session's agent only."""
    tm = _FakeToolManager(task_claim_unsafe_names=frozenset({"ask_user"}))
    entered = set_current_graph_node_id("node-1")
    try:
        await _two_questions(tm)
    finally:
        reset_current_graph_node_id(entered)
    assert tm.executed == ["c1", "c2"]


@pytest.mark.asyncio
async def test_a_round_with_a_call_the_caller_answers_stays_in_the_turn() -> None:
    tm = _FakeToolManager(client_side_names=frozenset({"external__pick"}))
    result = await _two_questions(tm, name="external__pick")
    assert tm.executed == ["c1", "c2"]
    assert result and result[0].role == "tool"


@pytest.mark.asyncio
async def test_routing_fires_claims_path_for_mixed_batch_with_one_claimable() -> None:
    """A notifying call beside claimable ones does not keep a round in the turn: the claimable calls decide."""
    tm = _FakeToolManager(notifying_names=frozenset({"notify"}))
    with pytest.raises(ToolWaitPark):
        await _dispatch_tool_calls(
            [_call("n1", name="notify"), _call("c1"), _call("c2")],
            tool_manager=tm, principal=None, actions_out=[],
            tool_calls_as_claims_enabled=True,
            resolve_scoped_call=_resolver({
                "n1": ("x:tool:0:1", 1), "c1": ("x:tool:0:2", 2), "c2": ("x:tool:0:3", 3),
            }),
        )
    assert tm.executed == []


# ===========================================================================
# _dispatch_as_claims - own body: always raises, barrier-once,
# resolver-for-every-call, scoped notifying-result ids
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_as_claims_always_raises_never_returns() -> None:
    tm = _FakeToolManager()
    with pytest.raises(ToolWaitPark):
        await _dispatch_as_claims(
            [], [_call("c1")], tool_manager=tm, principal=None, actions_out=[],
            resolve_scoped_call=_resolver({"c1": ("x:tool:0:1", 1)}),
        )


@pytest.mark.asyncio
async def test_barrier_awaited_once_before_any_resolve() -> None:
    calls_order: list[str] = []

    def _resolve(raw_id: str) -> tuple[str, int]:
        calls_order.append(f"resolve:{raw_id}")
        return (f"x:tool:0:{raw_id}", 1)

    async def _barrier() -> None:
        calls_order.append("barrier")

    tm = _FakeToolManager(notifying_names=frozenset({"notify"}))
    with pytest.raises(ToolWaitPark):
        await _dispatch_as_claims(
            [_call("n1", name="notify")], [_call("c1")],
            tool_manager=tm, principal=None, actions_out=[],
            resolve_scoped_call=_resolve, await_dispatch_barrier=_barrier,
        )
    assert calls_order == ["barrier", "resolve:n1", "resolve:c1"]
    assert calls_order.count("barrier") == 1


@pytest.mark.asyncio
async def test_no_barrier_is_a_noop_when_none() -> None:
    """The chat/workspace surface never binds a barrier - None must not
    be called or raise."""
    tm = _FakeToolManager()
    with pytest.raises(ToolWaitPark):
        await _dispatch_as_claims(
            [], [_call("c1")], tool_manager=tm, principal=None, actions_out=[],
            resolve_scoped_call=_resolver({"c1": ("x:tool:0:1", 1)}),
            await_dispatch_barrier=None,
        )


@pytest.mark.asyncio
async def test_resolver_called_for_every_call_notifying_and_claimable() -> None:
    resolved: list[str] = []

    def _resolve(raw_id: str) -> tuple[str, int]:
        resolved.append(raw_id)
        return (f"x:tool:0:{raw_id}", 1)

    tm = _FakeToolManager(notifying_names=frozenset({"notify"}))
    with pytest.raises(ToolWaitPark) as excinfo:
        await _dispatch_as_claims(
            [_call("n1", name="notify")], [_call("c1"), _call("c2")],
            tool_manager=tm, principal=None, actions_out=[],
            resolve_scoped_call=_resolve,
        )
    assert resolved == ["n1", "c1", "c2"]
    assert excinfo.value.outstanding_task_ids == ["x:tool:0:c1", "x:tool:0:c2"]


@pytest.mark.asyncio
async def test_notifying_results_carry_scoped_ids_not_raw_ids() -> None:
    tm = _FakeToolManager(notifying_names=frozenset({"notify"}))
    with pytest.raises(ToolWaitPark) as excinfo:
        await _dispatch_as_claims(
            [_call("n1", name="notify")], [_call("c1")],
            tool_manager=tm, principal=None, actions_out=[],
            resolve_scoped_call=_resolver({
                "n1": ("x:tool:0:1", 1), "c1": ("x:tool:0:2", 2),
            }),
        )
    notifying_results = excinfo.value.notifying_results
    assert len(notifying_results) == 1
    scoped_id, result_part = notifying_results[0]
    # The tuple's own key is the SCOPED id - what _node_dispatch.py's
    # ToolCallTask row creation actually keys off - not the raw provider
    # id ("n1") deliver_notifying's own ToolResultPart still carries.
    assert scoped_id == "x:tool:0:1"
    assert result_part.output == "notified notify"


@pytest.mark.asyncio
async def test_event_key_is_synthetic_not_pub_sub() -> None:
    """ToolWaitPark.event_key is observability-only (its own docstring) -
    keyed on the first outstanding task, never looked up by anything."""
    tm = _FakeToolManager()
    with pytest.raises(ToolWaitPark) as excinfo:
        await _dispatch_as_claims(
            [], [_call("c1"), _call("c2")],
            tool_manager=tm, principal=None, actions_out=[],
            resolve_scoped_call=_resolver({
                "c1": ("x:tool:0:1", 1), "c2": ("x:tool:0:2", 2),
            }),
        )
    assert excinfo.value.event_key == "tool_wait:x:tool:0:1"


@pytest.mark.asyncio
async def test_call_ids_map_every_scoped_id_to_the_providers_raw_id_notifying_and_claimable() -> None:
    """The park carries ``scoped id -> provider raw id`` for EVERY call of the batch, notifying ones included: the model
    only knows the raw id, so each result handed back must be stamped with it (S1b)."""
    tm = _FakeToolManager(notifying_names=frozenset({"notify"}))
    with pytest.raises(ToolWaitPark) as excinfo:
        await _dispatch_as_claims(
            [_call("raw_n1", name="notify")], [_call("raw_c1"), _call("raw_c2")],
            tool_manager=tm, principal=None, actions_out=[],
            resolve_scoped_call=_resolver({
                "raw_n1": ("x:tool:0:1", 1), "raw_c1": ("x:tool:0:2", 2), "raw_c2": ("x:tool:0:3", 3),
            }),
        )
    assert excinfo.value.call_ids == {
        "x:tool:0:1": "raw_n1", "x:tool:0:2": "raw_c1", "x:tool:0:3": "raw_c2",
    }
