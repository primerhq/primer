"""A turn whose database went away under a statement is handed back, and runs again."""

from __future__ import annotations

import pytest

from primer.model.except_ import StorageUnreachableError
from primer.model.workspace_session import SessionMessageKind, SessionStatus
from primer.session.turns import has_open_turn

from tests.worker.test_completed_turn_reclaim import (  # noqa: F401  (``world`` is used by name)
    KEY,
    _CountingExecutor,
    _World,
    _until,
    world,
)


class _CutOffOnceExecutor(_CountingExecutor):
    """The world's counting executor, cut once: its first ``invoke()`` raises the database going away under the
    statement, and every later call behaves as in the world."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.cut_once = True

    async def invoke(self, messages, **kwargs):
        if self.cut_once:
            self.cut_once = False
            raise StorageUnreachableError("cut off")
        async for event in super().invoke(messages, **kwargs):
            yield event


@pytest.mark.asyncio
async def test_the_turn_runs_again_when_the_database_is_back(world: _World) -> None:
    """The pool's ``StorageUnreachableError`` arm: the turn's lease goes back with the row untouched, and the next
    claim runs the turn for real."""
    await world.create_session()
    await world.steer("first")
    pool_a = world.pool("wrk-a")

    # The world builds plain counting executors; cut the first one's invoke once.
    real_build = pool_a._build_session_executor

    async def build_cut_once(session):
        executor = await real_build(session)
        return _CutOffOnceExecutor(executor._world, executor._session)

    pool_a._build_session_executor = build_cut_once  # type: ignore[method-assign]

    assert await world.claim_and_run(pool_a) == 1

    # The database went away under the statement: the turn was handed back, the row was not ended and no turn
    # error was recorded on it (the arm leaves the row untouched).
    assert world.llm_calls == [], f"the cut-off executor answered: {world.llm_calls}"
    assert world.outcomes[-1].entity_noop, "the hand-back was not a no-op hand-back"
    row = await world.row()
    assert row.status != SessionStatus.ENDED, "the lost database ended the session"
    assert row.last_turn_error is None, "the hand-back recorded a turn error"
    assert has_open_turn(world.ws.lines(), cursor=0), "the hand-back closed the unanswered message"
    assert world.engine._leases[KEY].claimed_by is None, "the hand-back left the lease claimed"

    # The database is back: the hand-back lease is still claimable and the next claim runs the turn for real.
    assert await world.claim_and_run(world.pool("wrk-b")) == 1
    assert world.llm_calls == ["first"], f"the turn did not run again exactly once: {world.llm_calls}"
    await _until(
        lambda: not has_open_turn(world.ws.lines(), cursor=0),
        "the reply was never written",
    )
    assert [r["kind"] for r in world.ws.records()].count(
        SessionMessageKind.ASSISTANT_TOKEN.value
    ) == 1, "the reply was written more than once"
    row = await world.row()
    assert row.status == SessionStatus.WAITING and row.turn_status == "idle", "the row does not rest as after a normal turn"
    assert row.turn_no == 1, "the second run did not commit its turn"
    assert row.last_turn_error is None
    assert KEY not in world.engine._leases, "the second run did not drop its lease"
    assert not has_open_turn(world.ws.lines(), cursor=0)
