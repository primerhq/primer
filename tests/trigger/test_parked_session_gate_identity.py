"""A ``parked_session`` subscription wakes the park that created it, not a later park that reuses the raw tool_call_id.

A provider repeats its ``tool_call_id`` across rounds. ``subscribe_to_trigger``
stamps its Subscription with the session and that raw id and parks with
``resume_metadata["subscription_id"]``; the dispatcher also requires the
park's own yield to carry this subscription's id. A subscription for any other
park is orphaned: skipped (``skipped_session_unparked``) and deleted, nothing
published.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

import primer.trigger.subscribers.parked_session as ps
from primer.bus.scheduler_tasks import WaitSweeper
from primer.model.except_ import ConflictError
from primer.model.principal import PrincipalRef
from primer.model.session_wait import SessionWait
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.trigger import DelayedTriggerConfig, ParkedSessionSubConfig, Subscription, Trigger
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import WAKE_ENTRY_KEY
from primer.session.task_gates import gate_entries
from primer.session.waits import WaitDeps
from primer.session.yields import flip_sessions_parked_on
from primer.trigger.fire_id import make_fire_id
from primer.trigger.service import ServiceDeps, delete_subscription, delete_trigger
from primer.trigger.subscribers import DispatchDeps
from tests.conftest import _FakeStorageProvider


# A platform-owned subscription: these tests keep testing dispatch rather than ownership.
_PLATFORM = PrincipalRef.system()

SESSION = "s-gate-id"
RAW = "call_0"


class _Bus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    async def publish(self, key: str, payload: dict) -> None:
        self.published.append((key, payload))


@pytest.fixture(autouse=True)
def _no_rank_refusal(monkeypatch):
    async def _none(*_a, **_k):
        return None  # the rank check is orthogonal: these tests are about which park a fire reaches

    monkeypatch.setattr(ps, "refuse_steer_above_fire", _none)


def _sub(sub_id: str) -> Subscription:
    return Subscription(owner=_PLATFORM, 
        id=sub_id, trigger_id="tr-1", created_at=datetime.now(UTC),
        config=ParkedSessionSubConfig(session_id=SESSION, tool_call_id=RAW, parked_at=datetime(2026, 1, 1, tzinfo=UTC)),
    )


def _session(yielded: dict) -> WorkspaceSession:
    return WorkspaceSession(
        id=SESSION, workspace_id="ws-g", binding=AgentSessionBinding(kind="agent", agent_id="agt"), status=SessionStatus.RUNNING,
        created_at=datetime.now(UTC), parked_status="parked", parked_at=datetime.now(UTC), parked_event_key=yielded["event_key"],
        parked_state={"tool_call_id": RAW, "yielded": yielded},
    )


def _approval_gate() -> dict:
    return {
        "tool_name": "_approval", "event_key": f"tool_approval:{SESSION}:{RAW}",
        "resume_metadata": {
            "policy_id": "pol", "approval_type": "required", "gate_id": "a" * 32, "approvers": None,
            "original_call": {"id": RAW, "name": "delete_workspace", "arguments": {}},
        },
    }


def _trigger_park(sub_id: str) -> dict:
    return {
        "tool_name": "subscribe_to_trigger", "event_key": "trigger:tr-1",
        "resume_metadata": {"subscription_id": sub_id, "trigger_id": "tr-1"},
    }


async def _fire(sp, sub: Subscription, bus: _Bus):
    return await ps.ParkedSessionDispatcher().dispatch(
        sub, rendered_payload="", fire_context={"fired": True}, fire_id="f-1",
        deps=DispatchDeps(storage_provider=sp, claim_engine=None, event_bus=bus),
    )


@pytest.mark.asyncio
async def test_an_orphaned_subscription_does_not_wake_a_later_approval_gate():
    sp, bus = _FakeStorageProvider(), _Bus()
    await sp.get_storage(WorkspaceSession).create(_session(_approval_gate()))
    old = _sub("sb-old")
    await sp.get_storage(Subscription).create(old)

    result = await _fire(sp, old, bus)

    assert bus.published == [], "the stale subscription's fire was published onto the approval gate"
    assert (result.ok, result.skipped, result.error_code) == (True, True, "skipped_session_unparked")
    assert await sp.get_storage(Subscription).get("sb-old") is None, "the orphan must delete itself"
    row = await sp.get_storage(WorkspaceSession).get(SESSION)
    assert row.parked_status == "parked", "the approval gate is untouched"


@pytest.mark.asyncio
async def test_a_subscription_for_an_earlier_trigger_park_does_not_wake_the_current_one():
    """Two trigger parks under one raw id: only the subscription the CURRENT park created may wake it."""
    sp, bus = _FakeStorageProvider(), _Bus()
    await sp.get_storage(WorkspaceSession).create(_session(_trigger_park("sb-new")))
    old, new = _sub("sb-old"), _sub("sb-new")
    for sub in (old, new):
        await sp.get_storage(Subscription).create(sub)

    stale = await _fire(sp, old, bus)
    assert bus.published == [] and stale.skipped is True
    assert await sp.get_storage(Subscription).get("sb-old") is None

    fresh = await _fire(sp, new, bus)
    assert fresh.ok and not fresh.skipped
    assert [k for k, _ in bus.published] == ["trigger:tr-1"]
    assert bus.published[0][1][WAKE_ENTRY_KEY] == "sb-new", "the fire names the subscription it answers: a redelivered copy cannot decide a later park"
    assert await sp.get_storage(Subscription).get("sb-new") is None, "the one-shot subscription is consumed"


class _FlippingBus(_Bus):
    """A bus that, like the listener, flips whatever is parked on the key it publishes."""

    def __init__(self, sessions) -> None:
        super().__init__()
        self._sessions = sessions

    async def publish(self, key: str, payload: dict) -> None:
        await super().publish(key, payload)
        await flip_sessions_parked_on(key, payload, session_storage=self._sessions, engine=None)


@pytest.mark.asyncio
async def test_a_park_in_flight_on_the_old_shared_trigger_key_is_still_woken_by_the_dispatcher():
    """Back-compat of the session-scoped trigger key: a park written by an earlier build stored ``trigger:tr-1``;
    the dispatcher publishes the key the PARK stored, so the subscription still wakes it, through the real flip,
    and nothing needs a migration."""
    sp = _FakeStorageProvider()
    sessions = sp.get_storage(WorkspaceSession)
    await sessions.create(_session(_trigger_park("sb-old")))
    sub = _sub("sb-old")
    await sp.get_storage(Subscription).create(sub)
    bus = _FlippingBus(sessions)

    result = await _fire(sp, sub, bus)

    assert (result.ok, result.skipped) == (True, False)
    assert [k for k, _ in bus.published] == ["trigger:tr-1"], "the key the park stored, not a freshly built one"
    row = await sessions.get(SESSION)
    assert row.parked_status == "resumable" and row.parked_state["resume_event_payload"]["fire_context"] == {"fired": True}


@pytest.mark.asyncio
async def test_a_park_that_carries_no_subscription_id_is_never_woken_by_a_subscription():
    sp, bus = _FakeStorageProvider(), _Bus()
    yielded = _trigger_park("sb-x")
    del yielded["resume_metadata"]["subscription_id"]
    await sp.get_storage(WorkspaceSession).create(_session(yielded))
    sub = _sub("sb-x")
    await sp.get_storage(Subscription).create(sub)

    result = await _fire(sp, sub, bus)

    assert bus.published == [] and result.skipped is True


# ---- a park with tool jobs: a fire goes to the key of the job's own wait ----------------------------------------------------------------------------

JOB_KEY = f"trigger:{SESSION}:tr-1"
ROUND_KEY = f"tool_wait:{SESSION}:0:x"


def _job_entries(sub_id: str, *, child_graph: bool) -> list[dict]:
    """The listed wait of a job that subscribed as ``sub_id``: its own, or one of the graph its call runs."""
    meta = {"subscription_id": sub_id, "trigger_id": "tr-1"}
    gate = {"tool_call_id": RAW, "yielded": {"tool_name": "subscribe_to_trigger", "event_key": JOB_KEY, "resume_metadata": meta}}
    if child_graph:
        entry = {"node_id": "c", "tool_call_id": RAW, "tool_name": "subscribe_to_trigger", "event_key": JOB_KEY, "resume_metadata": meta}
        gate = {"yielded": {"tool_name": "_approval", "event_key": JOB_KEY}, "graph_checkpoint": {"pending_agent_yields": [entry]}}
    return gate_entries(ToolCallTask(
        id=f"{SESSION}/x:tool:0:1", session_id=SESSION, turn_no=0, tool_name="t", record_seq=1, created_at=datetime.now(UTC),
        state=ToolCallTaskState.GATED, gate=gate,
    ))


def _job_round(entries: list[dict]) -> WorkspaceSession:
    return WorkspaceSession(
        id=SESSION, workspace_id="ws-g", binding=AgentSessionBinding(kind="agent", agent_id="agt"), status=SessionStatus.RUNNING,
        created_at=datetime.now(UTC), parked_status="parked", parked_at=datetime.now(UTC), parked_tool_batches=True,
        parked_event_key=ROUND_KEY, parked_event_keys=[ROUND_KEY, *[e["event_key"] for e in entries]],
        parked_state={"kind": "tool_wait", "outstanding_task_ids": [f"{SESSION}/x:tool:0:1"], "pending_task_gates": entries},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("child_graph", [False, True], ids=["a node's job", "a child graph in a job"])
async def test_a_fire_reaches_the_wait_of_the_job_that_subscribed(child_graph):
    sp = _FakeStorageProvider()
    sessions = sp.get_storage(WorkspaceSession)
    await sessions.create(_job_round(_job_entries("sb-j", child_graph=child_graph)))
    sub = _sub("sb-j")
    await sp.get_storage(Subscription).create(sub)
    bus = _FlippingBus(sessions)

    result = await _fire(sp, sub, bus)

    assert (result.ok, result.skipped) == (True, False)
    assert [k for k, _ in bus.published] == [JOB_KEY]
    replies = (await sessions.get(SESSION)).parked_state["resume_event_payloads"]
    assert [r["event_key"] for r in replies.values()] == [JOB_KEY], "the flip takes a key that is not the park's primary"
    assert await sp.get_storage(Subscription).get("sb-j") is None


@pytest.mark.asyncio
async def test_a_fire_before_the_job_listed_its_wait_keeps_the_subscription():
    sp, bus = _FakeStorageProvider(), _Bus()
    await sp.get_storage(WorkspaceSession).create(_job_round([]))
    sub = _sub("sb-j")
    await sp.get_storage(Subscription).create(sub)

    result = await _fire(sp, sub, bus)

    assert bus.published == [] and (result.skipped, result.error_code) == (True, "skipped_park_pending")
    assert await sp.get_storage(Subscription).get("sb-j") is not None


# ---- a graph park: the fire is published onto the PRIMARY's key -------------------------------------------------------------------------------------
# ``respond_to_yield`` answers the park's primary (``yielded``, the first pending entry projected on top). A subscription whose entry is a SIBLING of
# the primary carries its id too, so the "does an entry carry my subscription" check passes, and the fire would be published onto the primary's key:
# another node's approval gate, decided by a trigger result.

PRIMARY_KEY = f"tool_approval:{SESSION}:B:{RAW}"
SIBLING_KEY = "trigger:tr-1"


def _graph_session(*, primary: str) -> WorkspaceSession:
    """Node B parked on an approval gate and node A on ``subscribe_to_trigger`` (sub ``sb-A``), both under the raw id ``call_0``; ``primary`` is the key on top."""
    b = {
        "node_id": "B", "tool_call_id": RAW, "tool_name": "_approval", "event_key": PRIMARY_KEY,
        "resume_metadata": {"gate_id": "b" * 32, "approvers": None, "original_call": {"id": RAW, "name": "delete_workspace", "arguments": {}}},
    }
    a = {
        "node_id": "A", "tool_call_id": RAW, "tool_name": "subscribe_to_trigger", "event_key": SIBLING_KEY,
        "resume_metadata": {"subscription_id": "sb-A", "trigger_id": "tr-1"},
    }
    top = b if primary == PRIMARY_KEY else a
    return WorkspaceSession(
        id=SESSION, workspace_id="ws-g", binding=AgentSessionBinding(kind="agent", agent_id="agt"), status=SessionStatus.RUNNING,
        created_at=datetime.now(UTC), parked_status="parked", parked_at=datetime.now(UTC), parked_event_key=primary,
        parked_event_keys=[PRIMARY_KEY, SIBLING_KEY],
        parked_state={
            "tool_call_id": RAW,
            "yielded": {"tool_name": top["tool_name"], "event_key": primary, "resume_metadata": dict(top["resume_metadata"]), "event_keys": [PRIMARY_KEY, SIBLING_KEY]},
            "graph_checkpoint": {"pending_toolcalls": [], "pending_agent_yields": [top, a if top is b else b], "pending_dispatch": []},
        },
    )


@pytest.mark.asyncio
async def test_a_sibling_nodes_subscription_does_not_reach_the_primary_approval():
    sp, bus = _FakeStorageProvider(), _Bus()
    await sp.get_storage(WorkspaceSession).create(_graph_session(primary=PRIMARY_KEY))
    sub = _sub("sb-A")
    await sp.get_storage(Subscription).create(sub)

    result = await _fire(sp, sub, bus)

    assert bus.published == [], "the trigger result was published onto sibling B's approval gate"
    assert (result.ok, result.skipped) == (True, True)
    assert await sp.get_storage(Subscription).get("sb-A") is not None, "the subscription is pending, only not primary: it must not be deleted"
    assert (await sp.get_storage(WorkspaceSession).get(SESSION)).parked_status == "parked"


@pytest.mark.asyncio
async def test_the_subscription_fires_once_its_entry_is_the_primary():
    """The control: the same graph park with the trigger node on top. The fire reaches the park the subscription created."""
    sp, bus = _FakeStorageProvider(), _Bus()
    await sp.get_storage(WorkspaceSession).create(_graph_session(primary=SIBLING_KEY))
    sub = _sub("sb-A")
    await sp.get_storage(Subscription).create(sub)

    result = await _fire(sp, sub, bus)

    assert result.ok and not result.skipped
    assert [k for k, _ in bus.published if k.startswith(("trigger:", "tool_approval:"))] == [SIBLING_KEY]
    assert await sp.get_storage(Subscription).get("sb-A") is None


# ---- a deleted trigger or subscription ends the waits on it (a deleted source never fires, so nothing else would) -----------------------------------

_GONE = {"cancelled": True, "cancel_reason": "gone"}


def _deleted_deps(sp, bus: _Bus) -> DispatchDeps:
    return DispatchDeps(storage_provider=sp, claim_engine=None, event_bus=bus)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session", "sub_id", "key"),
    [
        (lambda: _session(_trigger_park("sb-d")), "sb-d", "trigger:tr-1"),
        (lambda: _job_round(_job_entries("sb-d", child_graph=False)), "sb-d", JOB_KEY),
        (lambda: _graph_session(primary=PRIMARY_KEY), "sb-A", SIBLING_KEY),
    ],
    ids=["a park", "a tool job's gate", "a graph node behind another gate"],
)
async def test_a_deleted_source_wakes_the_park_waiting_on_it(session, sub_id, key):
    sp = _FakeStorageProvider()
    sessions = sp.get_storage(WorkspaceSession)
    await sessions.create(session())
    sub = _sub(sub_id)
    await sp.get_storage(Subscription).create(sub)
    bus = _FlippingBus(sessions)

    await ps.end_waits_for_deleted([sub], "gone", _deleted_deps(sp, bus))

    [(published, payload)] = bus.published
    assert (published, {k: v for k, v in payload.items() if not k.startswith("__")}) == (key, _GONE)
    assert (await sessions.get(SESSION)).parked_status == "resumable"
    assert await sp.get_storage(Subscription).get(sub_id) is None


def _stored_wait(sub_id: str, state: str) -> SessionWait:
    return SessionWait(
        id="wait-d", session_id=SESSION, workspace_id="ws-g", tool_name="subscribe_to_trigger", tool_call_id=RAW, event_keys=[JOB_KEY],
        resume_metadata={"subscription_id": sub_id}, on="a trigger", created_at=datetime.now(UTC), state=state,
    )


@pytest.mark.asyncio
async def test_a_deleted_source_fires_the_stored_wait():
    sp = _FakeStorageProvider()
    idle = _session(_trigger_park("sb-d")).model_copy(update={"parked_status": None, "parked_state": None, "status": SessionStatus.WAITING})
    await sp.get_storage(WorkspaceSession).create(idle)
    await sp.get_storage(SessionWait).create(_stored_wait("sb-d", "waiting"))
    sub = _sub("sb-d")
    await sp.get_storage(Subscription).create(sub)

    await ps.end_waits_for_deleted([sub], "gone", _deleted_deps(sp, _Bus()))

    wait = await sp.get_storage(SessionWait).get("wait-d")
    assert (wait.state, wait.payload) == ("fired", _GONE)
    assert await sp.get_storage(Subscription).get("sb-d") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "wait_state", "refused"),
    [
        ({"turn_status": "running", "parked_status": None}, None, True),
        ({"turn_status": "running", "parked_status": None}, "cancelled", False),
        ({"status": SessionStatus.ENDED, "parked_status": None}, None, False),
    ],
    ids=["the park is still being written", "its wait was cancelled in the running turn", "the session ended"],
)
async def test_a_delete_never_strands_a_session_it_cannot_wake(row, wait_state, refused):
    sp, bus = _FakeStorageProvider(), _Bus()
    await sp.get_storage(WorkspaceSession).create(_session(_trigger_park("sb-d")).model_copy(update=row))
    sub = _sub("sb-d")
    await sp.get_storage(Subscription).create(sub)
    if wait_state is not None:
        await sp.get_storage(SessionWait).create(_stored_wait("sb-d", wait_state))

    if refused:
        with pytest.raises(ConflictError):
            await ps.end_waits_for_deleted([sub], "gone", _deleted_deps(sp, bus))
    else:
        await ps.end_waits_for_deleted([sub], "gone", _deleted_deps(sp, bus))

    assert bus.published == []
    assert (await sp.get_storage(Subscription).get("sb-d") is not None) is refused


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", ["trigger", "subscription"])
async def test_a_delete_through_the_service_tells_the_waiting_session(deleted):
    sp, bus = _FakeStorageProvider(), _Bus()
    await sp.get_storage(WorkspaceSession).create(_session(_trigger_park("sb-d")))
    now = datetime.now(UTC)
    await sp.get_storage(Trigger).create(Trigger(id="tr-1", slug="tr-1", name="t", config=DelayedTriggerConfig(fire_at=now), created_at=now))
    await sp.get_storage(Subscription).create(_sub("sb-d"))
    deps = ServiceDeps(storage_provider=sp, event_bus=bus)

    if deleted == "trigger":
        await delete_trigger(trigger_id="tr-1", deps=deps)
    else:
        await delete_subscription(trigger_id="tr-1", subscription_id="sb-d", deps=deps)

    [(_key, payload)] = bus.published
    assert payload["cancel_reason"].startswith(f"the {deleted} was deleted")
    assert await sp.get_storage(Subscription).get("sb-d") is None
    assert (await sp.get_storage(Trigger).get("tr-1") is None) is (deleted == "trigger")


# ---- a one-time trigger's only fire passed a wait over: the sweep wakes it, since no later fire will ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trigger", "row", "refused", "wakes"),
    [
        ({}, {}, None, "fire"),
        ({}, {}, "outranked", "refusal"),
        ({}, {"turn_status": "running", "parked_status": None}, None, None),
        ({"enabled": True}, {}, None, None),
        ({"last_fired_id": None}, {}, None, None),
    ],
    ids=["the park has landed", "the fire is refused", "the park is still being written", "not over yet", "switched off before it fired"],
)
async def test_the_sweep_wakes_what_a_one_time_triggers_fire_passed_over(monkeypatch, trigger, row, refused, wakes):
    async def _refusal(*_a, **_k):
        return refused

    monkeypatch.setattr(ps, "refuse_steer_above_fire", _refusal)
    sp, bus, now = _FakeStorageProvider(), _Bus(), datetime.now(UTC)
    await sp.get_storage(WorkspaceSession).create(_session(_trigger_park("sb-d")).model_copy(update=row))
    await sp.get_storage(Trigger).create(Trigger(
        id="tr-1", slug="tr-1", name="t", config=DelayedTriggerConfig(fire_at=now), created_at=now,
        **{"enabled": False, "last_fired_at": now, "last_fired_id": make_fire_id("tr-1", now), **trigger},
    ))
    await sp.get_storage(Subscription).create(_sub("sb-d"))

    await WaitSweeper(wait_deps=WaitDeps(
        storage_provider=sp, scheduler=None, claim_engine=None, workspace_registry=None, event_bus=bus,
    ))._tick()

    assert (await sp.get_storage(Subscription).get("sb-d") is None) is (wakes is not None)
    if wakes is None:
        assert bus.published == []
        return
    [(key, payload)] = bus.published
    assert key == "trigger:tr-1"
    if wakes == "fire":
        assert payload["ok"] is True and payload["fire_context"]["fire_id"] == make_fire_id("tr-1", now)
    else:
        assert payload["cancelled"] is True and "will not fire again" in payload["cancel_reason"]
