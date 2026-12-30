"""The stored wait: its model, its one-shot firing and its message delivery.

A wait is a ``SessionWait`` row. ``create_wait`` stores one from a tool's ``Yielded``; ``fire_wait`` fires it
exactly once (one conditional write ``waiting -> fired|timed_out``), runs the tool's resume hook the way the park
resume does, and delivers the result as a machine message through ``deliver_steer``; a delivery the wake path refuses
ends the wait ``cancelled`` with the reason and is never retried.

The storage is parametrized over SQLite and Postgres (the one test database, through ``tests/pg_gate.py``).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from primer.events.redaction import MASK
from primer.model.chat import ToolCallResult
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.provider import SqliteConfig
from primer.model.workspace_session import SessionStatus
from primer.model.yield_ import YieldCancelled, Yielded, with_wake_entry
from primer.session.waits import (
    WaitDeps,
    _wait_on_description,
    _wait_view,
    cancel_wait,
    create_wait,
    fire_wait,
    fire_waits_for_key,
    list_waits,
    drop_session_waits,
    wait_call_result,
    wait_message_text,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.python_runner.provider import python_tool_resume
from primer.worker.yield_resume_registry import register_resume_hook
from tests.pg_gate import postgres_marks, require_postgres_url
from tests.session._peer_fakes import (
    FakeBus,
    FakeEngine,
    FakeRegistry,
    FakeScheduler,
    World,
    seed_session,
)

TOOL = "test_wait_probe_tool"
HOOK_RESULT = '{"ok": 1}'

#: The resolver test's hook, registered once at module level (the registry refuses a DIFFERENT hook under one
#: name).
RESOLVER_TOOL = "test_wait_resolver_tool"
_RESOLVER_SEEN: list[Any] = []


async def _deps_resolver(toolset_id: str) -> Any:
    _RESOLVER_SEEN.append(toolset_id)
    return f"provider-for-{toolset_id}"


async def _awaiting_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    """The resolver test's hook: it resolves through the context's resolver and delivers what it resolved to."""
    resolved = await context.resolve_provider("toolset-xyz")
    return ToolCallResult(output=str(resolved))


register_resume_hook(RESOLVER_TOOL, _awaiting_hook)


def _stub_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    """The resume hook the plan's tests stub: the result is the tool's own."""
    return ToolCallResult(output=HOOK_RESULT)


register_resume_hook(TOOL, _stub_hook)

#: The elapsed-stamp test's hook, registered once at module level (like the resolver's): it reports how long the
#: wait waited, from the parked_at_iso stamp.
ELAPSED_TOOL = "test_wait_elapsed_tool"


def _elapsed_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    parked_at_iso = resume_metadata.get("parked_at_iso")
    elapsed = 0.0
    if parked_at_iso:
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(parked_at_iso)).total_seconds()
    return ToolCallResult(output=json.dumps({"elapsed_seconds": elapsed}))


register_resume_hook(ELAPSED_TOOL, _elapsed_hook)


#: A hook that records what a cancel hands it and then fails, registered once like the others.
CANCEL_TOOL = "test_wait_cancel_tool"
_CANCELLED_WITH: list[Any] = []


def _failing_clean_up(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    _CANCELLED_WITH.append((payload, context.session_id, context.resolve_provider))
    raise RuntimeError("the clean-up failed")


register_resume_hook(CANCEL_TOOL, _failing_clean_up)

#: A python toolset's tool: its hook is the user's code.
PYTHON_TOOL = "test_wait_userland__slow"
register_resume_hook(PYTHON_TOOL, python_tool_resume)


def _yielded(**over: Any) -> Yielded:
    fields: dict[str, Any] = {
        "tool_name": TOOL,
        "event_key": "probe:default",
        "timeout": 60.0,
        "resume_metadata": {"pattern": "a/path"},
    }
    fields.update(over)
    return Yielded(**fields)


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks("the session wait tests"))])
async def world(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    """A real storage provider (SQLite file, or the one test Postgres database) with the suite's wake-side
    fakes."""
    if request.param == "sqlite":
        sp: Any = SqliteStorageProvider(SqliteConfig(path=tmp_path / "waits.sqlite"))
    else:
        from tests.storage.test_system_state import _parse_postgres_url

        sp = PostgresStorageProvider(
            _parse_postgres_url(require_postgres_url("the session wait tests"))
        )
    await sp.initialize()
    try:
        yield World(
            sp=sp, registry=FakeRegistry(), scheduler=FakeScheduler(),
            engine=FakeEngine(), bus=FakeBus(),
        )
    finally:
        await sp.aclose()


def _deps(world: World) -> WaitDeps:
    return WaitDeps(
        storage_provider=world.sp,
        scheduler=world.scheduler,
        claim_engine=world.engine,
        workspace_registry=world.registry,
        event_bus=world.bus,
    )


async def _seed(world: World, status: SessionStatus = SessionStatus.WAITING) -> str:
    sid = f"ses-wait-{uuid4().hex[:10]}"
    await seed_session(world, sid=sid, status=status)
    return sid


def _instructions(world: World, sid: str) -> list[str]:
    """The messages the fake workspace recorded for the session."""
    ws = world.registry.workspace("ws-1")
    slot = ws.slots.get(sid)
    return list(slot.appended) if slot else []


# --- the list's refresh signal ----------------------------------------------


@pytest.mark.asyncio
async def test_a_wait_says_when_it_is_made_fires_and_ends(world: World) -> None:
    sid = await _seed(world)
    store = world.sp.get_event_store()
    await store.ensure_schema()
    after_id = await store.max_id()
    fired, dropped = [
        await create_wait(
            world.sp, session_id=sid, workspace_id="ws-1", yielded=_yielded(event_keys=[f"probe:say:{n}"]), tool_call_id=f"call-{n}",
        )
        for n in (1, 2)
    ]
    await fire_wait(_deps(world), fired, {"x": 1}, timed_out=False)
    await cancel_wait(world.sp, session_id=sid, wait_id=dropped.id)

    events = await store.read_after(after_id, limit=200, session_id=sid)
    said = [(e.payload["wait_id"], e.payload["state"], e.workspace_id) for e in events if e.event_type == "wait.changed"]
    assert said == [
        (fired.id, "waiting", "ws-1"), (dropped.id, "waiting", "ws-1"), (fired.id, "fired", "ws-1"), (dropped.id, "cancelled", "ws-1"),
    ]


# --- create ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_wait_stores_the_keys_deadline_and_description(world: World) -> None:
    """The wait carries the yielded keys (event_keys, or the single key), the deadline its timeout gives it, and a
    one-line description built from the tool and its resume metadata."""
    sid = await _seed(world)
    now = datetime.now(UTC)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:a", "probe:b"], timeout=120.0),
        tool_call_id="call-1", now=now,
    )
    assert wait.id.startswith("wait-")
    assert wait.session_id == sid and wait.workspace_id == "ws-1"
    assert wait.tool_name == TOOL and wait.tool_call_id == "call-1"
    assert wait.event_keys == ["probe:a", "probe:b"]
    assert wait.state == "waiting" and wait.delivered is False and wait.fired_at is None
    assert (wait.deadline - now).total_seconds() == pytest.approx(120.0, abs=1.0)
    assert wait.on and TOOL in wait.on, "the description names the tool"
    # The stored metadata carries the park stamp (parked_at_iso), so the resume hook computes elapsed time.
    stored_row = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored_row.resume_metadata["parked_at_iso"] == now.isoformat()
    # A wait without its own timeout has no time limit.
    plain = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(timeout=None, event_keys=["probe:c"]),
        tool_call_id="call-2", now=now,
    )
    assert plain.deadline is None and wait_call_result(plain)["deadline"] is None
    # The row is stored and listable.
    listed = await list_waits(world.sp, session_id=sid)
    assert {w.id for w in listed} == {wait.id, plain.id}


def test_wait_call_result_is_the_spec_shape() -> None:
    """The immediate result's exact shape."""
    from primer.session.waits import SessionWait

    wait = SessionWait(
        id="wait-x", session_id="ses-x", workspace_id="ws-1",
        tool_name=TOOL, tool_call_id="call-x", event_keys=["probe:x"],
        resume_metadata={}, on="waiting on probe:x",
        deadline=datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 11, 11, 0, 0, tzinfo=UTC),
        state="waiting",
    )
    assert wait_call_result(wait) == {
        "waiting": True,
        "wait_id": "wait-x",
        "on": "waiting on probe:x",
        "deadline": "2026-12-11T12:00:00+00:00",
        "note": "This call returned without waiting. When it fires you will get a message with its result; carry on or end your turn.",
    }


# --- fire and deliver ------------------------------------------------------


@pytest.mark.asyncio
async def test_fire_runs_the_resume_hook_and_delivers_once(world: World) -> None:
    """Two firings of the same wait deliver ONE message: the first wins the conditional write, the second is a
    no-op."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:fire"]), tool_call_id="call-fire",
    )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:fire", payload={"x": 1})
    assert fired == 1
    again = await fire_waits_for_key(_deps(world), event_key="probe:fire", payload={"x": 1})
    assert again == 0, "the wait fired once"

    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is True and stored.fired_at is not None

    messages = _instructions(world, sid)
    assert len(messages) == 1, messages
    text = messages[0]
    assert text.startswith("[wait "), text
    assert json.dumps({"ok": 1}) in text or HOOK_RESULT in text, text
    assert "(call call-fire)" in text, text
    # The message text helper agrees with what was delivered.
    assert wait_message_text(wait, json.loads(HOOK_RESULT), timed_out=False) == text


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("page", [None, "page-1"])
async def test_the_turn_a_pages_wait_starts_is_the_pages(world: World, page: str | None, repeat: bool) -> None:
    """The viewer wrote to the session after the page's run set the wait, so the session last ran as the viewer alone."""
    viewer = PrincipalRef(type="user", id="ada", display="Ada", role="admin", source="local", user_id="ada")
    maker = viewer.model_copy(update={"artifact_id": page})
    sid = f"ses-wait-{uuid4().hex[:10]}"
    await seed_session(world, sid=sid, turn_person=viewer)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1", yielded=_yielded(resume_metadata={"repeat": repeat}), tool_call_id="call-1",
        run_as=maker,
    )

    assert await fire_wait(_deps(world), wait, {"id": 7}, timed_out=False)

    assert len(_instructions(world, sid)) == 1
    assert (await world.sessions.get(sid)).turn_person == maker


@pytest.mark.asyncio
async def test_a_wake_for_an_earlier_call_does_not_fire_a_later_wait_on_its_key(world: World) -> None:
    """A provider can repeat a call id, so a late copy of an old wake can reach a new wait under the same key."""
    sid = await _seed(world)
    await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1", tool_call_id="call-again",
        yielded=_yielded(event_keys=[f"probe:{sid}"], resume_metadata={"subscription_id": "sub-new"}),
    )
    fired = [
        await fire_waits_for_key(_deps(world), event_key=f"probe:{sid}", payload=with_wake_entry({"x": 1}, entry))
        for entry in ("sub-old", "sub-new")
    ]
    assert fired == [0, 1]


@pytest.mark.asyncio
async def test_a_timeout_fires_with_the_timeout_wording(world: World) -> None:
    """A timed-out wait fires with the timed-out message; the state is timed_out."""
    from primer.model.yield_ import YieldTimeout

    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:to"]), tool_call_id="call-to",
    )
    ok = await fire_wait(_deps(world), wait, YieldTimeout(elapsed_seconds=60.0), timed_out=True)
    assert ok is True
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "timed_out" and stored.delivered is True
    messages = _instructions(world, sid)
    assert len(messages) == 1 and "[wait " in messages[0] and "timed out" in messages[0], messages


@pytest.mark.asyncio
async def test_a_cancelled_session_is_not_reopened(world: World) -> None:
    """A wait whose session an operator cancelled is never delivered to: the wake refuses it, the wait ends
    ``cancelled`` with the reason."""
    sid = await _seed(world, status=SessionStatus.ENDED)
    row = await world.sessions.get(sid)
    row.ended_reason = "cancelled"
    await world.sessions.update(row)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:gone"]), tool_call_id="call-gone",
    )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:gone", payload={"x": 1})
    assert fired == 1
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "cancelled" and stored.delivered is False
    assert stored.end_note, "the reason the wake refused it"
    assert _instructions(world, sid) == [], "nothing was sent"


@pytest.mark.asyncio
async def test_a_completed_session_is_reopened_and_delivered(world: World) -> None:
    """An event wakes an ended session whatever its restartable end: the message is delivered and the wait's
    delivery recorded."""
    sid = await _seed(world, status=SessionStatus.ENDED)
    row = await world.sessions.get(sid)
    row.ended_reason = "completed"
    await world.sessions.update(row)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:reopen"]), tool_call_id="call-reopen",
    )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:reopen", payload={"x": 1})
    assert fired == 1
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is True
    assert len(_instructions(world, sid)) == 1, "the message was delivered"
    reopened = await world.sessions.get(sid)
    assert reopened.status is not SessionStatus.ENDED, "the session reopened"


@pytest.mark.asyncio
async def test_an_event_for_a_deleted_session_is_harmless(world: World) -> None:
    """The session row is gone (deleted): the wait still fires and the delivery fails softly - no crash, no retry
    storm."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:deleted"]), tool_call_id="call-deleted",
    )
    await world.sessions.delete(sid)
    fired = await fire_waits_for_key(_deps(world), event_key="probe:deleted", payload={"x": 1})
    assert fired == 1
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is False


# --- plain words -----------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "meta", "words"),
    [
        (
            "wait_for_event",
            {"event_types": ["session.ended", "session.replied"], "matches": [{"path": "session_id", "op": "eq", "value": "sess-3f9a"}]},
            "session.ended, session.replied where session_id is sess-3f9a",
        ),
        (
            "wait_for_event",
            {"event_types": ["hook.*"], "matches": [{"path": "payload.token", "op": "prefix", "value": "abc123"}], "has_rule": True},
            f"hook.* where payload.token starts with {MASK} (and a rule)",
        ),
        ("watch_files", {"paths": ["reports/", "notes.md"]}, "changes to reports/, notes.md"),
        ("subscribe_to_trigger", {"trigger_id": "tr-1", "trigger_name": "Nightly report"}, "Nightly report"),
        ("subscribe_to_channel_event", {"trigger_id": "tr-1"}, "tr-1"),
        ("sleep", {"requested_seconds": 30}, "a timer"),
        ("canvas_wait", {"ids": ["submit_btn"]}, "input on the canvas from submit_btn"),
        ("__mcp_task__", {"tool_name": "build_index"}, "a task of build_index"),
        ("toolbox__hold", {"subscription_id": "evsub-1"}, "toolbox__hold"),
    ],
)
def test_what_a_wait_waits_for_in_plain_words(tool: str, meta: dict, words: str) -> None:
    assert _wait_on_description(tool, meta) == words


@pytest.mark.parametrize(
    ("matches", "watched"),
    [
        ([{"path": "session_id", "op": "eq", "value": "sess-3f9a"}], "sess-3f9a"),
        ([{"path": "parent_session_id", "op": "eq", "value": "sess-3f9a"}], None),
        ([{"path": "session_id", "op": "prefix", "value": "sess-3"}], None),
        ([], None),
    ],
)
def test_a_view_names_the_one_session_a_wait_watches(matches: list, watched: str | None) -> None:
    from primer.model.session_wait import SessionWait

    wait = SessionWait(
        session_id="sess-1", workspace_id="ws", tool_name="wait_for_event", tool_call_id="tc", on="x",
        event_keys=["k"], resume_metadata={"matches": matches}, created_at=datetime.now(UTC),
    )
    assert _wait_view(wait, may_cancel=True).waits_for_session == watched


# --- cancel, list, drop ----------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_wait_refuses_another_sessions_wait(world: World) -> None:
    """An unknown id and another session's wait answer not-found; a wait that is not waiting answers
    conflict."""
    sid = await _seed(world)
    other = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:cancel"]), tool_call_id="call-cancel",
    )
    with pytest.raises(NotFoundError):
        await cancel_wait(world.sp, session_id=other, wait_id=wait.id)
    with pytest.raises(NotFoundError):
        await cancel_wait(world.sp, session_id=sid, wait_id="wait-nope")
    cancelled = await cancel_wait(world.sp, session_id=sid, wait_id=wait.id, reason="the person changed their mind")
    assert cancelled.state == "cancelled" and cancelled.end_note == "the person changed their mind"
    with pytest.raises(ConflictError):
        await cancel_wait(world.sp, session_id=sid, wait_id=wait.id)


@pytest.mark.asyncio
async def test_a_cancel_runs_the_tools_hook_and_survives_its_failure(world: World) -> None:
    """The hook is told the wait was cancelled and gets the resolver, so the tool can remove what it left."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(tool_name=CANCEL_TOOL, event_keys=["probe:hook"]), tool_call_id="call-hook",
    )
    _CANCELLED_WITH.clear()
    cancelled = await cancel_wait(
        world.sp, session_id=sid, wait_id=wait.id, reason="done with it", resolve_provider=_deps_resolver,
    )
    assert cancelled.state == "cancelled"
    [(payload, session_id, resolver)] = _CANCELLED_WITH
    assert isinstance(payload, YieldCancelled) and payload.reason == "done with it"
    assert session_id == sid and resolver is _deps_resolver


@pytest.mark.asyncio
async def test_a_cancel_does_not_wait_for_a_slow_python_tools_hook(world: World, monkeypatch) -> None:
    """A python tool's hook is the user's code: the canceller goes on, and the hook runs to its end."""
    monkeypatch.setattr("primer.session.waits._USER_HOOK_WAIT_S", 0.05)
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1", tool_call_id="call-slow",
        yielded=_yielded(tool_name=PYTHON_TOOL, event_keys=["probe:slow"], resume_metadata={"toolset_id": "userland", "tool_id": "slow"}),
    )
    released, ran = asyncio.Event(), asyncio.Event()

    async def slow_provider(_toolset_id: str) -> Any:
        await released.wait()
        ran.set()
        raise RuntimeError("no such toolset")

    cancelled = await asyncio.wait_for(
        cancel_wait(world.sp, session_id=sid, wait_id=wait.id, resolve_provider=slow_provider), timeout=5,
    )
    assert cancelled.state == "cancelled" and not ran.is_set()
    released.set()
    await asyncio.wait_for(ran.wait(), timeout=5)


@pytest.mark.asyncio
async def test_drop_session_waits_cancels_only_waiting(world: World) -> None:
    """A session's end drops its waits: the waiting ones are cancelled with the reason; the fired ones are left as
    their record."""
    sid = await _seed(world)
    waiting = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:d1"]), tool_call_id="call-d1",
    )
    fired = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:d2"]), tool_call_id="call-d2",
    )
    await fire_wait(_deps(world), fired, {"x": 1}, timed_out=False)
    dropped = await drop_session_waits(world.sp, session_id=sid, reason="the session ended")
    assert dropped == 1
    after = {w.id: w for w in await list_waits(world.sp, session_id=sid, state=None)}
    assert after[waiting.id].state == "cancelled"
    assert after[waiting.id].end_note == "the session ended"
    assert after[fired.id].state == "fired", "the fired wait keeps its record"


@pytest.mark.asyncio
async def test_list_waits_filters_by_state(world: World) -> None:
    sid = await _seed(world)
    waiting = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:l1"]), tool_call_id="call-l1",
    )
    done = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:l2"]), tool_call_id="call-l2",
    )
    await fire_wait(_deps(world), done, {"x": 1}, timed_out=False)
    assert [w.id for w in await list_waits(world.sp, session_id=sid)] == [waiting.id]
    assert [w.id for w in await list_waits(world.sp, session_id=sid, state="fired")] == [done.id]
    assert await list_waits(world.sp, session_id="ses-nobody") == []

# --- the lead read of 960565d40: key queries and the resolver --------------


@pytest.mark.asyncio
async def test_fire_waits_for_key_queries_by_key_and_finds_every_match(world: World) -> None:
    """A firing moves rows out of the waiting filter, so paging the whole waiting set by offset while firing inside
    the loop skips rows: the matches are collected first, then fired."""
    sid = await _seed(world)
    for i in range(250):
        await create_wait(
            world.sp, session_id=sid, workspace_id="ws-1",
            yielded=_yielded(event_keys=["probe:many"]), tool_call_id=f"call-many-{i}",
        )
    for i in range(50):
        await create_wait(
            world.sp, session_id=sid, workspace_id="ws-1",
            yielded=_yielded(event_keys=["probe:other"]), tool_call_id=f"call-other-{i}",
        )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:many", payload={"x": 1})
    assert fired == 250, "every match on the key fired, not the first page's worth"
    states = [w.state for w in await list_waits(world.sp, session_id=sid, state=None)]
    assert states.count("fired") == 250
    waiting = await list_waits(world.sp, session_id=sid, state="waiting")
    assert len(waiting) == 50, "the other key's waits are untouched"


@pytest.mark.asyncio
async def test_fire_passes_the_deps_resolver_to_the_resume_hook(world: World) -> None:
    """Python-toolset and MCP yielding tools resolve their provider through ResumeContext.resolve_provider:
    fire_wait hands the wait's deps resolver to the hook."""
    _RESOLVER_SEEN.clear()
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=Yielded(
            tool_name=RESOLVER_TOOL, event_key="probe:resolver",
            timeout=60.0, resume_metadata={},
        ),
        tool_call_id="call-resolver",
    )
    deps = WaitDeps(
        storage_provider=world.sp,
        scheduler=world.scheduler,
        claim_engine=world.engine,
        workspace_registry=world.registry,
        event_bus=world.bus,
        resolve_provider=_deps_resolver,
    )
    assert await fire_wait(deps, wait, {"x": 1}, timed_out=False) is True
    messages = _instructions(world, sid)
    assert len(messages) == 1 and "provider-for-toolset-xyz" in messages[0], messages
    assert _RESOLVER_SEEN == ["toolset-xyz"], "the hook resolved through the deps resolver"


# --- the park stamp and the one-shot write ---------------------------------


@pytest.mark.asyncio
async def test_a_direct_second_fire_of_the_same_wait_is_a_no_op(world: World) -> None:
    """fire_wait on an already-fired wait loses the conditional write: it answers False and delivers
    nothing."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:direct"]), tool_call_id="call-direct",
    )
    assert await fire_wait(_deps(world), wait, {"x": 1}, timed_out=False) is True
    assert await fire_wait(_deps(world), wait, {"x": 1}, timed_out=False) is False, "the wait fired once"
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is True
    assert len(_instructions(world, sid)) == 1, "the second fire delivered nothing"


@pytest.mark.asyncio
async def test_a_wait_hook_sees_the_elapsed_time_from_the_park_stamp(world: World) -> None:
    """A sleep-style hook firing on a wait created N seconds earlier reports the elapsed time (from the
    parked_at_iso stamp)."""
    sid = await _seed(world)
    created = datetime.now(UTC) - timedelta(seconds=30)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=Yielded(
            tool_name=ELAPSED_TOOL, event_key="probe:elapsed",
            timeout=60.0, resume_metadata={"requested_seconds": 30.0},
        ),
        tool_call_id="call-elapsed", now=created,
    )
    assert await fire_waits_for_key(_deps(world), event_key="probe:elapsed", payload={}) == 1
    text = _instructions(world, sid)[0]
    result = json.loads(text.split("): ", 1)[1])
    assert result["elapsed_seconds"] > 25.0, text
