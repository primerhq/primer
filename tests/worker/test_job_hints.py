"""The jobs a release frees are marked due at once: after a round parks, and after a job ends."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from primer.int.claim import ClaimKind, ParkRequest, ReleaseOutcome
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.worker.job_hints import hint_freed_jobs
from primer.worker.pool import WorkerPool
from primer.worker.yield_runtime import ToolWaitParkedState
from tests.conftest import _InMemoryStorage

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
_QUEUED, _DONE, _FAILED = ToolCallTaskState.QUEUED, ToolCallTaskState.DONE, ToolCallTaskState.FAILED


class _Engine:
    def __init__(self) -> None:
        self.marked: list[str] = []

    async def mark_resumable(self, kind, entity_id, **_kw) -> None:
        assert kind is ClaimKind.TOOL_CALL
        self.marked.append(entity_id)

    async def release(self, lease, *, outcome) -> None:
        return None


async def _pool(*jobs: tuple[str, ToolCallTaskState, list[str]]):
    """A pool stand-in holding the rows of one round: ``(id, state, after)`` each."""
    tasks = _InMemoryStorage(ToolCallTask)
    for job_id, state, after in jobs:
        await tasks.create(ToolCallTask(
            id=job_id, session_id="s", turn_no=0, tool_name="t", state=state, record_seq=1, created_at=NOW,
            after=after, batch_task_ids=[job for job, _state, _after in jobs],
        ))
    engine = _Engine()
    return SimpleNamespace(_storage=SimpleNamespace(get_storage=lambda _cls: tasks), _engine=engine), engine


def _job_lease(job_id: str):
    return SimpleNamespace(kind=ClaimKind.TOOL_CALL, entity_id=job_id)


_ENDED_RELEASE = ReleaseOutcome(success=True, drop_lease=True)


async def test_a_job_that_ended_frees_only_the_jobs_that_now_wait_for_nothing():
    pool, engine = await _pool(
        ("first", _DONE, []),
        ("next", _QUEUED, ["first"]),
        ("waits-for-two", _QUEUED, ["first", "other"]),
        ("other", _QUEUED, []),
        ("already-run", _DONE, ["first"]),
    )

    await hint_freed_jobs(pool, _job_lease("first"), _ENDED_RELEASE)

    assert engine.marked == ["next"]


async def test_a_job_that_failed_frees_the_next_one_too():
    pool, engine = await _pool(("first", _FAILED, []), ("next", _QUEUED, ["first"]))

    await hint_freed_jobs(pool, _job_lease("first"), _ENDED_RELEASE)

    assert engine.marked == ["next"]


async def test_a_job_that_goes_back_to_the_queue_frees_nothing():
    pool, engine = await _pool(("first", _QUEUED, []), ("next", _QUEUED, ["first"]))

    await hint_freed_jobs(pool, _job_lease("first"), ReleaseOutcome(success=False, drop_lease=False))

    assert engine.marked == []


def _parked(*ids: str) -> ReleaseOutcome:
    blob = ToolWaitParkedState(
        outstanding_task_ids=list(ids), notifying_task_ids=[], event_key="tool_wait:s:1", llm_messages=[], turn_no=0,
        started_at=NOW,
    ).to_jsonable()
    return ReleaseOutcome(
        success=True, drop_lease=True,
        park=ParkRequest(parked_state=blob, parked_event_key="tool_wait:s:1", parked_until=None, parked_at=NOW),
    )


async def test_a_session_that_parked_a_round_frees_the_jobs_that_wait_for_nothing():
    """Through the pool's own release, the one point every handler releases through."""
    pool, engine = await _pool(("a", _QUEUED, []), ("b", _QUEUED, []), ("after-a", _QUEUED, ["a"]))
    lease = SimpleNamespace(kind=ClaimKind.SESSION, entity_id="s")
    pool._active_scopes, pool._release_timeout_seconds = {}, 5.0

    await WorkerPool._release_lease(pool, lease, _parked("a", "b", "after-a"))

    assert engine.marked == ["a", "b"]


async def test_a_hint_that_fails_does_not_fail_the_release():
    pool, engine = await _pool(("first", _DONE, []), ("next", _QUEUED, ["first"]))

    async def _broken(*_args, **_kw):
        raise RuntimeError("the bus is gone")

    engine.mark_resumable = _broken

    await hint_freed_jobs(pool, _job_lease("first"), _ENDED_RELEASE)
