"""A canvas wait that loses its way out ends as unanswerable (stop-waiting, Task 1).

A canvas write (an operator's batch, or a clear) that leaves a parked ``canvas_wait`` with nothing able to end it
wakes the wait at once: the row is flipped to resumable holding the unanswerable payload, the payload is published on
the wait's event key, and the resume hook hands the agent ``{"ended": "unanswerable", "reason": <code>, "ids"}`` and
leaves no subscription behind. Judged on the written state alone: a write that disables and re-enables in one batch
keeps the wait, and a write that leaves one waking element does too. A wait on a disabled element is refused before
it parks, as a wait on an element that never sends the kind is.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
import pytest_asyncio

from tests.canvas._fakes import World, make_world, seed_session
from tests.events._users import seed_account_of
from primer.canvas.lang import parse_program
from primer.canvas.wait import CANVAS_WAIT_TOOL
from primer.model.event import EventSubscription
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.workspace_session import SessionStatus
from primer.model.yield_ import ToolContext, YieldToWorker
from primer.toolset.canvas import build_canvas_toolset, canvas_wait_resume
from primer.worker.yield_resume_registry import ResumeContext
from primer.worker.yield_runtime import classify_marker_payload

NOW = datetime(2026, 12, 6, 9, 0, 0, tzinfo=UTC)

PROGRAM = 'root = Column([b1, b2])\nb1 = Button("One")\nb2 = Button("Two")'


@pytest_asyncio.fixture
async def world() -> World:
    w = make_world()
    # The session is an admin's: the flip's guarded write and the wake's recorder never block on its person.
    admin = PrincipalRef(type="user", id="u-admin", display="admin", role="admin", source="local")
    await seed_account_of(w.sp, admin)
    await seed_session(w, initiated_by=admin)
    await w.service.apply(
        session_id="s1", workspace_id="ws-1", statements=parse_program(PROGRAM), unit="line", base_rev=None, source="agent", by="agent",
    )
    return w


@pytest.fixture
def provider(world: World):
    return build_canvas_toolset(storage_provider=world.sp, event_bus=world.bus, workspace_registry=world.registry)


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(tool_call_id="call-1", session_id="s1", workspace_id="ws-1")


def resume_context(provider, session_id: str | None = "s1") -> ResumeContext:
    async def resolve_provider(toolset_id: str):
        assert toolset_id == "canvas"
        return provider

    return ResumeContext(
        tool_name=CANVAS_WAIT_TOOL, tool_call_id="call-1", session_id=session_id, resolve_provider=resolve_provider,
    )


async def _wait(provider, ctx, **arguments):
    """The Yielded a wait that parks returns (the provider raises it as YieldToWorker)."""
    with pytest.raises(YieldToWorker) as exc:
        await provider.call(tool_name="canvas_wait", arguments=arguments, ctx=ctx)
    return exc.value.yielded


async def _park(world: World, yielded) -> None:
    """The park row the worker writes after the tool returns: the state the write's re-check reads."""
    row = await world.sessions.get("s1")
    await world.sessions.update(row.model_copy(update={
        "parked_status": "parked", "parked_event_key": yielded.event_key, "status": SessionStatus.WAITING,
        "parked_at": NOW,
        "parked_state": {"yielded": {**yielded.to_jsonable(), "tool_name": CANVAS_WAIT_TOOL}},
    }))


async def _operator(world: World, source: str) -> None:
    await world.service.apply(
        session_id="s1", workspace_id="ws-1", statements=parse_program(source), unit="line", base_rev=None, source="operator", by="operator",
    )


async def _subscriptions(world: World) -> list[EventSubscription]:
    return list((await world.sp.get_storage(EventSubscription).list(OffsetPage(offset=0, length=50))).items)


async def _resumed(world: World, provider, yielded) -> dict:
    """The row's stamped wake, run through the classifier the worker runs, into the wait's resume hook: the agent's result."""
    row = await world.sessions.get("s1")
    stamped = (row.parked_state or {})["resume_event_payload"]
    classified = classify_marker_payload(stamped, parked_at=NOW)
    result = await canvas_wait_resume(yielded.resume_metadata, classified.payload, resume_context(provider))
    return json.loads(result.output)


# ---- a write that removes the waited way out wakes the wait (the defect) --------------------------------------------------


async def test_disabling_the_waited_button_ends_the_wait(provider, ctx, world):
    y = await _wait(provider, ctx, ids=["b1"])
    await _park(world, y)
    await _operator(world, "b1.disabled = true")
    row = await world.sessions.get("s1")
    assert row.parked_status == "resumable"
    assert (row.parked_state or {})["resume_event_payload"]["unanswerable"] == {"reason": "element_disabled", "ids": ["b1"]}
    [(key, payload)] = [(k, p) for k, p in world.bus.published if k == y.event_key]
    assert payload["unanswerable"] == {"reason": "element_disabled", "ids": ["b1"]}
    body = await _resumed(world, provider, y)
    assert (body["ended"], body["reason"], body["ids"]) == ("unanswerable", "element_disabled", ["b1"])
    assert await _subscriptions(world) == [], "the wait's subscription is discarded, as on timeout"
    assert await world.sp.get_event_store().get_cursor(y.resume_metadata["subscription_id"]) is None, "and so is its cursor"


async def test_disabling_a_container_ends_a_wait_on_its_child(provider, ctx, world):
    await world.service.apply(
        session_id="s1", workspace_id="ws-1", unit="line", base_rev=None, source="agent", by="agent",
        statements=parse_program('root = Column([box, b2])\nbox = Column([b1])\nb1 = Button("One")\nb2 = Button("Two")'),
    )
    y = await _wait(provider, ctx, ids=["b1"])
    await _park(world, y)
    await _operator(world, "box.disabled = true")
    row = await world.sessions.get("s1")
    assert row.parked_status == "resumable"
    assert (row.parked_state or {})["resume_event_payload"]["unanswerable"] == {"reason": "element_disabled", "ids": ["b1"]}
    body = await _resumed(world, provider, y)
    assert (body["ended"], body["reason"], body["ids"]) == ("unanswerable", "element_disabled", ["b1"])


async def test_removing_the_waited_element_ends_it(provider, ctx, world):
    y = await _wait(provider, ctx, ids=["b1"])
    await _park(world, y)
    await _operator(world, "del b1")
    row = await world.sessions.get("s1")
    assert row.parked_status == "resumable"
    assert (row.parked_state or {})["resume_event_payload"]["unanswerable"] == {"reason": "element_removed", "ids": ["b1"]}
    body = await _resumed(world, provider, y)
    assert (body["ended"], body["reason"], body["ids"]) == ("unanswerable", "element_removed", ["b1"])


async def test_a_clear_ends_a_parked_wait(provider, ctx, world):
    """clear routes through the same batch write, so the same re-check runs for it."""
    y = await _wait(provider, ctx, ids=["b1"])
    await _park(world, y)
    await world.service.clear(session_id="s1", workspace_id="ws-1", by="operator")
    row = await world.sessions.get("s1")
    assert row.parked_status == "resumable"
    assert (row.parked_state or {})["resume_event_payload"]["unanswerable"] == {"reason": "element_removed", "ids": ["b1"]}
    body = await _resumed(world, provider, y)
    assert (body["ended"], body["reason"], body["ids"]) == ("unanswerable", "element_removed", ["b1"])


async def test_a_wait_without_ids_on_an_emptied_canvas_ends_element_removed(provider, ctx, world):
    """No ids: every element was a candidate; a write that empties the canvas leaves none (ids come back empty)."""
    y = await _wait(provider, ctx)
    await _park(world, y)
    await _operator(world, "del b1\ndel b2")
    row = await world.sessions.get("s1")
    assert row.parked_status == "resumable"
    assert (row.parked_state or {})["resume_event_payload"]["unanswerable"] == {"reason": "element_removed", "ids": []}
    body = await _resumed(world, provider, y)
    assert (body["ended"], body["reason"], body["ids"]) == ("unanswerable", "element_removed", [])


async def test_a_post_park_write_that_turns_off_the_waited_wake_ends_it(provider, ctx, world):
    """A Select only wakes its agent through its wake prop: a write that turns it off removes the last way out
    (reported as element_removed: the plan's codes are the two states, and a sends-rule blocker is not a disablement)."""
    await world.service.apply(
        session_id="s1", workspace_id="ws-1", unit="line", base_rev=None, source="agent", by="agent",
        statements=parse_program('root = Column([sel, b2])\ndel b1\nsel = Select("Pick", ["a", "b"], wake=true)'),
    )
    y = await _wait(provider, ctx, ids=["sel"])
    await _park(world, y)
    await _operator(world, "sel.wake = false")
    row = await world.sessions.get("s1")
    assert row.parked_status == "resumable"
    assert (row.parked_state or {})["resume_event_payload"]["unanswerable"] == {"reason": "element_removed", "ids": ["sel"]}
    body = await _resumed(world, provider, y)
    assert (body["ended"], body["reason"], body["ids"]) == ("unanswerable", "element_removed", ["sel"])


# ---- a write that leaves a way out keeps the wait --------------------------------------------------------------------------


async def test_a_write_that_leaves_one_waking_element_keeps_the_wait(provider, ctx, world):
    """No ids: any element can end the wait. b1 loses its way out, b2 keeps its, so the wait keeps going (guard)."""
    y = await _wait(provider, ctx)
    await _park(world, y)
    await _operator(world, "b1.disabled = true")
    row = await world.sessions.get("s1")
    assert row.parked_status == "parked" and "resume_event_payload" not in (row.parked_state or {})
    assert [k for k, _ in world.bus.published if k == y.event_key] == [], "b2 can still end the wait: nothing was published for it"
    assert len(await _subscriptions(world)) == 1


async def test_disable_then_reenable_in_one_batch_keeps_the_wait(provider, ctx, world):
    """Judged on the written state alone (Review Focus 4): a batch that disables and re-enables leaves the button enabled."""
    y = await _wait(provider, ctx, ids=["b1"])
    await _park(world, y)
    await _operator(world, "b1.disabled = true\nb1.disabled = false")
    assert not (await world.canvas("s1")).elements["b1"]["props"].get("disabled"), "the batch's last word is that b1 is enabled"
    row = await world.sessions.get("s1")
    assert row.parked_status == "parked" and "resume_event_payload" not in (row.parked_state or {})
    assert len(await _subscriptions(world)) == 1


# ---- a wait on a disabled element is refused before it parks -----------------------------------------------------------------


async def test_a_wait_on_a_disabled_button_is_refused_before_parking(provider, ctx, world):
    await world.service.apply(
        session_id="s1", workspace_id="ws-1", unit="line", base_rev=None, source="agent", by="agent",
        statements=parse_program("b1.disabled = true"),
    )
    result = await provider.call(tool_name="canvas_wait", arguments={"ids": ["b1"]}, ctx=ctx)
    assert result.is_error and json.loads(result.output) == {
        "type": "validation-error", "message": "this wait could never end: 'b1' (Button) is disabled",
    }
    assert await _subscriptions(world) == []
    assert await world.sp.get_event_store().active_cursor_floor() is None, "the cursor the wait pinned is gone too"


async def test_a_wait_on_a_child_of_a_disabled_container_is_refused_before_parking(provider, ctx, world):
    await world.service.apply(
        session_id="s1", workspace_id="ws-1", unit="line", base_rev=None, source="agent", by="agent",
        statements=parse_program('root = Column([box, b2])\nbox = Column([b1])\nb1 = Button("One")\nb2 = Button("Two")\nbox.disabled = true'),
    )
    result = await provider.call(tool_name="canvas_wait", arguments={"ids": ["b1"]}, ctx=ctx)
    assert result.is_error and json.loads(result.output) == {
        "type": "validation-error", "message": "this wait could never end: 'b1' (Button) is inside a disabled container",
    }
    assert await _subscriptions(world) == []


async def test_a_sibling_of_a_disabled_button_does_not_refuse_the_wait(provider, ctx, world):
    """With ids, only the named elements are judged: b2 can still end a wait on b1's sibling's canvas, and b2 itself parks."""
    await world.service.apply(
        session_id="s1", workspace_id="ws-1", unit="line", base_rev=None, source="agent", by="agent",
        statements=parse_program("b1.disabled = true"),
    )
    assert (await _wait(provider, ctx, ids=["b2"])).tool_name == "canvas_wait"
