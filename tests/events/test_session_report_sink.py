"""The ``SessionReportSink`` (report-back design 3.2): the child's ``session.ended`` reports to the target exactly once.

The tests drive the REAL :class:`EventDispatcher` over the in-memory world of
``tests/session/_peer_fakes.py`` (the real ``send_peer_message``, ``deliver_steer``
and ``wake_session``; the only fakes are the storage, the bus, the scheduler and the
workspace handle). The report text is pinned exactly: one block, the end reason and
the final answer cut at 2,000 characters.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from primer.events.dispatcher import EventDispatcher
from primer.events.recorder import recorder_for
from primer.model.event import EventSubscription
from primer.model.except_ import NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    LastTurnError,
    SessionMessageKind,
    SessionMessageRecord,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.graph_end import graph_end_record
from tests.session._peer_fakes import (
    FakeWorkspace,
    make_world,
    records,
    seed_session,
    seed_workspace,
)
from primer.workspace.session_factory import create_report_subscription

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
USER = PrincipalRef(type="user", id="u1", display="u1", role="user", source="local")

CHILD = "ses-a"
PARENT = "ses-b"
WORKSPACE = "ws-1"
PREFIX = f"[from session {CHILD} (agent planner)]"

#: The exact final-answer suffix the cut report carries.
CUT_SUFFIX = " (cut; read the full transcript with workspaces__read_workspace_session_messages)"


class _ReadingWorkspace(FakeWorkspace):
    """A :class:`FakeWorkspace` that also serves each session's ``messages.jsonl`` (the sink reads the final answer from the
    transcript; the real handle's reader is the ``WorkspaceSource`` single-file path)."""

    def __init__(self, transcripts: dict[str, str] | None = None) -> None:
        super().__init__()
        self.transcripts = transcripts or {}

    async def read_file(self, rel: str) -> str:
        prefix, suffix = ".state/sessions/", "/messages.jsonl"
        if rel.startswith(prefix) and rel.endswith(suffix):
            sid = rel[len(prefix):-len(suffix)]
            if sid in self.transcripts:
                return self.transcripts[sid]
        raise NotFoundError(rel)


def _assistant_line(text: str) -> str:
    from primer.model.chat import Message, TextPart

    return Message(role="assistant", parts=[TextPart(text=text)]).model_dump_json() + "\n"


async def _world(
    *,
    transcripts: dict[str, str] | None = None,
    child_ended_reason: str = "completed",
    child_last_turn_error: str | None = None,
    with_parent: bool = True,
    binding=None,
):
    """A child ``ses-a`` that just ended (named by its end reason) and an idle parent ``ses-b`` on the same workspace, both
    started by the workspace owner."""
    world = make_world(with_bus=True)
    world.registry.workspaces[WORKSPACE] = _ReadingWorkspace(transcripts)
    await seed_workspace(world, WORKSPACE, owners=["u1"])
    fields = dict(
        status=SessionStatus.ENDED,
        ended_reason=child_ended_reason,
        name="review",
        initiated_by=USER,
    )
    if child_last_turn_error is not None:
        fields["last_turn_error"] = LastTurnError(code=child_last_turn_error, at=NOW)
    await seed_session(world, sid=CHILD, binding=binding or AgentSessionBinding(agent_id="planner"), **fields)
    if with_parent:
        await seed_session(
            world, sid=PARENT, status=SessionStatus.WAITING, turn_no=1, initiated_by=USER,
        )
    return world


def _dispatcher(world) -> EventDispatcher:
    return EventDispatcher(
        storage_provider=world.sp,
        event_bus=world.bus,
        claim_engine=world.engine,
        scheduler=world.scheduler,
        workspace_registry=world.registry,
    )


async def _end_child(world) -> None:
    """Land the child's terminal event the way every end path does (the recorder is the sole writer of the row)."""
    row = await world.sessions.get(CHILD)
    await recorder_for(world.sp, world.bus).emit(
        "session.ended",
        workspace_id=WORKSPACE,
        session_id=CHILD,
        payload={"ended_reason": row.ended_reason},
    )


async def _report_subscriptions(world) -> list[EventSubscription]:
    return list(
        (await world.sp.get_storage(EventSubscription).find(None, OffsetPage(offset=0, length=100))).items
    )


def _user_inputs(world, sid: str = PARENT) -> list[str]:
    return [r["payload"]["text"] for r in records(world, sid) if r["kind"] == "user_input"]


@pytest.mark.parametrize(
    "ended_reason",
    ["completed", "failed", "cancelled", "force_deleted", "workspace_lost", "tool_turn_cap"],
)
async def test_the_parent_gets_one_report_naming_the_end_reason(ended_reason: str) -> None:
    """Every end path reports exactly once, naming its end reason (a failed child names its last_turn_error code too)."""
    world = await _world(
        child_ended_reason=ended_reason,
        child_last_turn_error="server_error" if ended_reason == "failed" else None,
    )
    child = await world.sessions.get(CHILD)
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)

    await _end_child(world)
    await _dispatcher(world).drain_once()

    inputs = _user_inputs(world)
    assert len(inputs) == 1, f"a redelivered or missed report: {inputs!r}"
    report = inputs[0][len(PREFIX) + 1:]  # past the peer prefix and its newline
    if ended_reason == "failed":
        expected = (
            f"Session review ({CHILD}) in workspace {WORKSPACE} ended: failed.\n"
            "Final answer: No final answer was recorded. (last_turn_error: server_error)"
        )
    else:
        expected = (
            f"Session review ({CHILD}) in workspace {WORKSPACE} ended: {ended_reason}.\n"
            "Final answer: No final answer was recorded."
        )
    assert report == expected
    # The one-shot subscription is collected with the delivery.
    assert await _report_subscriptions(world) == []
    # A second drain over the same log is a no-op.
    await _dispatcher(world).drain_once()
    assert len(_user_inputs(world)) == 1


async def test_a_redelivered_event_sends_no_second_report() -> None:
    """The delivered event id is recorded on the stored sink (the at-most-once record, design 3.2): a redelivery of the same
    event to the still-open one-shot (the crash between the record write and the one-shot completion) finds it, sends nothing
    and completes the subscription."""
    world = await _world()
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)
    [sub] = await _report_subscriptions(world)
    await _end_child(world)
    [event] = await world.sp.get_event_store().read_after(0, event_type_prefix="session.ended")
    # The state the crash leaves: the prior delivery's record is on the row, its completion is not.
    await world.sp.get_storage(EventSubscription).patch_if(
        sub.id,
        set_paths={("sink", "delivered_for_event_id"): event.id},
        where={("sink", "delivered_for_event_id"): [None]},
    )

    await _dispatcher(world).drain_once()
    assert _user_inputs(world) == [], "the redelivery sends no second report"
    assert await _report_subscriptions(world) == [], "the redelivery completes the one-shot"


async def test_a_gone_target_is_consumed() -> None:
    """A target that is gone (or otherwise refuses: rate, hops, access) is logged at INFO and consumed: the one-shot completes,
    the cursor moves on, and nothing is retried forever."""
    world = await _world(with_parent=False)
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)
    await _end_child(world)

    dispatcher = _dispatcher(world)
    await dispatcher.drain_once()
    assert _user_inputs(world) == []
    assert await _report_subscriptions(world) == [], "a refused report must complete the one-shot"
    # The cursor moved past the consumed event: the one-shot GC dropped it, and a later drain is a no-op.
    await dispatcher.drain_once()
    assert _user_inputs(world) == []


async def test_the_report_cuts_the_final_answer_at_2000_characters() -> None:
    world = await _world(transcripts={CHILD: _assistant_line("x" * 2500)})
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)
    await _end_child(world)
    await _dispatcher(world).drain_once()

    [text] = _user_inputs(world)
    assert (
        text
        == f"{PREFIX}\nSession review ({CHILD}) in workspace {WORKSPACE} ended: completed.\n"
        f"Final answer: {'x' * 2000}{CUT_SUFFIX}"
    )


async def test_a_child_with_a_final_answer_reports_it() -> None:
    world = await _world(transcripts={CHILD: _assistant_line("All done.")})
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)
    await _end_child(world)
    await _dispatcher(world).drain_once()

    [text] = _user_inputs(world)
    assert (
        text
        == f"{PREFIX}\nSession review ({CHILD}) in workspace {WORKSPACE} ended: completed.\n"
        "Final answer: All done."
    )


def _record(seq: int, kind: SessionMessageKind, **payload) -> str:
    return SessionMessageRecord(seq=seq, kind=kind, payload=payload, created_at=NOW).model_dump_json() + "\n"


def _graph_log(*, end_text: str | None, ended: str) -> str:
    """A graph run's log: one node's words, the End output when it differs from them, and the record ending the run,
    which a run stopped at a node's tool call never gets."""
    stop_reason = {"completed": "stop", "failed": "error", "cancelled": "tool_use"}[ended]
    lines = [
        _record(1, SessionMessageKind.ASSISTANT_TOKEN, text="raw answer"),
        _record(2, SessionMessageKind.DONE, stop_reason=stop_reason),
    ]
    if end_text is not None:
        lines.append(_record(3, SessionMessageKind.ASSISTANT_TOKEN, text=end_text, end_node_id="exit"))
    if ended != "cancelled":
        lines.append(graph_end_record(failed=ended == "failed").model_dump_json() + "\n")
    return "".join(lines)


@pytest.mark.parametrize(
    ("end_text", "ended", "expected"),
    [
        ("The report.", "completed", "The report."),
        (None, "completed", "raw answer"),
        (None, "failed", "No final answer was recorded."),
        (None, "cancelled", "No final answer was recorded."),
    ],
    ids=["an End record", "the End repeats the last node", "failed", "stopped at a tool call"],
)
async def test_a_graph_child_reports_its_answer(end_text: str | None, ended: str, expected: str) -> None:
    world = await _world(
        transcripts={CHILD: _graph_log(end_text=end_text, ended=ended)},
        child_ended_reason=ended,
        binding=GraphSessionBinding(graph_id="g"),
    )
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)
    await _end_child(world)
    await _dispatcher(world).drain_once()

    [text] = _user_inputs(world)
    assert text.endswith(f"Final answer: {expected}"), text


async def test_the_report_uses_the_child_name_falling_back_to_the_id() -> None:
    world = await _world()
    row = await world.sessions.get(CHILD)
    row.name = None
    await world.sessions.update(row)
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)
    await _end_child(world)
    await _dispatcher(world).drain_once()

    [text] = _user_inputs(world)
    assert text.startswith(f"{PREFIX}\nSession {CHILD} ({CHILD}) in workspace {WORKSPACE} ended: completed.")


async def test_a_gone_child_row_is_consumed_at_info() -> None:
    """A child row deleted after its end event is reported is impossible to report on: it is consumed at INFO, the one-shot
    completes, and nothing is retried. (capslog is unusable in this suite, so the level is captured with a plain handler.)"""
    import logging as _logging

    records: list[_logging.LogRecord] = []
    handler = _logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]

    world = await _world()
    await world.sessions.delete(CHILD)
    await create_report_subscription(world.sp, child_id=CHILD, target_session_id=PARENT)
    await recorder_for(world.sp, world.bus).emit(
        "session.ended", workspace_id=WORKSPACE, session_id=CHILD, payload={"ended_reason": "failed"},
    )
    logger = _logging.getLogger("primer.events.dispatcher")
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(_logging.INFO)
    try:
        await _dispatcher(world).drain_once()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
    assert _user_inputs(world) == []
    assert await _report_subscriptions(world) == []
    assert any(r.levelno == _logging.INFO and CHILD in r.getMessage() for r in records)
