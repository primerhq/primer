"""When a tool job may be claimed: its session's park lists it, and every job before it has ended.

The rule lives twice, ``ToolCallClaimAdapter.eligibility_sql`` (the Postgres claim query) and ``is_eligible`` (the in-memory
engine). One table of cases is run over both. The SQL half runs in the CI Postgres lane only (``tests/pg_gate.py``), inside
a transaction that is rolled back.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest_asyncio

from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind, ReleaseOutcome
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.session.tool_wait_batches import task_is_live_for_session
from primer.storage.sqlite import SqliteStorageProvider
from primer.worker.yield_runtime import ToolWaitParkedState
from tests.pg_gate import explicit_port, needs_postgres, require_postgres_url

_WHAT = "the tool-job eligibility tests"
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
_QUEUED, _RUNNING = ToolCallTaskState.QUEUED, ToolCallTaskState.RUNNING
_DONE, _FAILED, _GATED = ToolCallTaskState.DONE, ToolCallTaskState.FAILED, ToolCallTaskState.GATED


@dataclass(frozen=True)
class _Case:
    """One job and the rows around it.

    ``park`` is how the session holds the round: ``None`` (not parked yet), ``"parked"``, or ``"resumable"``;
    ``named`` says whether that park lists the job, ``graph`` whether it is a graph park's shape. ``after`` is the state
    of each job this one waits for (``None`` for one whose row is gone). ``session`` False stores no session row.
    """

    label: str
    eligible: bool
    state: ToolCallTaskState = _QUEUED
    after: tuple[ToolCallTaskState | None, ...] = ()
    session: bool = True
    park: str | None = "parked"
    named: bool = True
    graph: bool = False
    status: SessionStatus = SessionStatus.RUNNING
    cancel_requested: bool = False
    turn_no: int = 0


CASES = (
    _Case("parked round", True),
    _Case("running job of a parked round (an expired lease)", True, state=_RUNNING),
    _Case("job finished", False, state=_DONE),
    _Case("round not parked yet", False, park=None),
    _Case("round not parked yet, a running job", False, park=None, state=_RUNNING),
    _Case("resumable park that names it", True, park="resumable"),
    _Case("resumable park of the round before", False, park="resumable", named=False),
    _Case("graph park that names it", True, park="resumable", graph=True),
    _Case("graph park of the round before", False, park="resumable", named=False, graph=True),
    _Case("parked on a park that does not name it", False, named=False),
    _Case("parked on a graph park that does not name it", False, named=False, graph=True),
    _Case("turn moved on past a park that does not name it (the runner voids it)", True, named=False, turn_no=1),
    _Case("session ended while parked on it (the runner voids it)", True, status=SessionStatus.ENDED),
    _Case("turn moved on without it (the runner voids it)", True, park=None, turn_no=1),
    _Case("session ended (the runner voids it)", True, park=None, status=SessionStatus.ENDED),
    _Case("session being cancelled (the runner voids it)", True, park=None, cancel_requested=True),
    _Case("session row gone (the runner voids it)", True, session=False),
    _Case("job before it still queued", False, after=(_QUEUED,)),
    _Case("job before it still running", False, after=(_RUNNING,)),
    _Case("job before it gated", False, after=(_GATED,)),
    _Case("job before it gone", False, after=(None,)),
    _Case("job before it done", True, after=(_DONE,)),
    _Case("job before it failed", True, after=(_FAILED,)),
    _Case("one of two before it still running", False, after=(_DONE, _RUNNING)),
    _Case("both before it ended", True, after=(_DONE, _FAILED)),
)


def _park_blob(case: _Case, job_id: str) -> dict:
    listed = job_id if case.named else "another-job"
    if case.graph:
        return {"graph_checkpoint": {"pending_tool_waits": [
            {"node_id": "n", "outstanding_task_ids": [listed], "notifying_results": []},
        ]}}
    return ToolWaitParkedState(
        outstanding_task_ids=[listed], notifying_task_ids=[], event_key="tool_wait:s:1", llm_messages=[], turn_no=0,
        started_at=NOW,
    ).to_jsonable()


def _rows(case: _Case, prefix: str) -> tuple[WorkspaceSession | None, list[ToolCallTask], str]:
    """The session row, the job rows and the id of the job under test."""
    session_id, job_id = f"{prefix}-s", f"{prefix}-job"

    def job(row_id: str, state: ToolCallTaskState, after: list[str]) -> ToolCallTask:
        return ToolCallTask(
            id=row_id, session_id=session_id, turn_no=0, tool_name="workspace__write", state=state, record_seq=1,
            created_at=NOW, after=after,
        )

    before = [f"{prefix}-before{i}" for i in range(len(case.after))]
    jobs = [job(before[i], state, []) for i, state in enumerate(case.after) if state is not None]
    jobs.append(job(job_id, case.state, before))
    session = None
    if case.session:
        session = WorkspaceSession(
            id=session_id, workspace_id="w1", binding=AgentSessionBinding(agent_id="ag1"), status=case.status,
            created_at=NOW, turn_no=case.turn_no, cancel_requested=case.cancel_requested, parked_status=case.park,
            parked_state=_park_blob(case, job_id) if case.park else None, parked_at=NOW if case.park else None,
        )
    return session, jobs, job_id


@pytest_asyncio.fixture
async def sqlite_provider(tmp_path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=str(tmp_path / "jobs.sqlite")))
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


def _adapter(provider) -> ToolCallClaimAdapter:
    return ToolCallClaimAdapter(
        task_storage=provider.get_storage(ToolCallTask), session_storage=provider.get_storage(WorkspaceSession),
    )


async def _python_answers(provider) -> dict[str, bool]:
    adapter = _adapter(provider)
    answers: dict[str, bool] = {}
    for index, case in enumerate(CASES):
        session, jobs, job_id = _rows(case, f"c{index}")
        if session is not None:
            await provider.get_storage(WorkspaceSession).create(session)
        for row in jobs:
            await provider.get_storage(ToolCallTask).create(row)
        answers[case.label] = await adapter.is_eligible(job_id, NOW)
    return answers


async def test_python_half_answers_the_expected_column(sqlite_provider):
    assert await _python_answers(sqlite_provider) == {case.label: case.eligible for case in CASES}


def _pg_config(url: str) -> PostgresConfig:
    p = urlparse(url)
    return PostgresConfig(
        hostname=p.hostname or "localhost",
        port=explicit_port(p),
        username=p.username or "postgres",
        password=p.password or "",  # type: ignore[arg-type]
        database=(p.path or "/postgres").lstrip("/") or "postgres",
        db_schema=parse_qs(p.query).get("schema", ["public"])[0],
        pool=PoolConfig(min_size=1, max_size=4),
    )


@needs_postgres(_WHAT)
async def test_sql_half_answers_the_expected_column():
    from primer.storage.postgres import PostgresStorageProvider, _table_name_for

    pg = PostgresStorageProvider(_pg_config(require_postgres_url(_WHAT)))
    await pg.initialize()
    try:
        async with pg.pool.acquire() as conn:
            transaction = conn.transaction()
            await transaction.start()
            try:
                run = uuid.uuid4().hex[:12]
                wanted: dict[str, str] = {}
                for index, case in enumerate(CASES):
                    session, jobs, job_id = _rows(case, f"{run}-{index}")
                    if session is not None:
                        await pg.get_storage(WorkspaceSession).create(session, conn=conn)
                    for row in jobs:
                        await pg.get_storage(ToolCallTask).create(row, conn=conn)
                    wanted[job_id] = case.label
                table = f'"{pg.schema}"."{_table_name_for(ToolCallTask)}"'
                rule = _adapter(pg).eligibility_sql(schema=pg.schema)
                selected = await conn.fetch(
                    f"SELECT e.id FROM {table} e WHERE e.id = ANY($1::text[]) AND ({rule})", list(wanted),
                )
            finally:
                await transaction.rollback()
    finally:
        await pg.aclose()

    chosen = {record["id"] for record in selected}
    assert {label: job_id in chosen for job_id, label in wanted.items()} == {case.label: case.eligible for case in CASES}


async def test_a_job_is_claimed_once_its_round_parks_and_the_next_when_it_failed(sqlite_provider):
    """The whole life through the engine: nothing before the park, then one job at a time in order."""
    sessions = sqlite_provider.get_storage(WorkspaceSession)
    tasks = sqlite_provider.get_storage(ToolCallTask)
    session = WorkspaceSession(
        id="s1", workspace_id="w1", binding=AgentSessionBinding(agent_id="ag1"), status=SessionStatus.RUNNING,
        created_at=NOW, turn_no=0,
    )
    await sessions.create(session)
    for job_id, after in (("first", []), ("second", ["first"])):
        await tasks.create(ToolCallTask(
            id=job_id, session_id="s1", turn_no=0, tool_name="workspace__write", state=_QUEUED, record_seq=1,
            created_at=NOW, after=after,
        ))
    engine = InMemoryClaimEngine(adapters={ClaimKind.TOOL_CALL: _adapter(sqlite_provider)})
    await engine.upsert(ClaimKind.TOOL_CALL, "first")
    await engine.upsert(ClaimKind.TOOL_CALL, "second")

    async def claim() -> list:
        return await engine.claim_due("w", max_count=10, kinds=[ClaimKind.TOOL_CALL])

    assert await claim() == []

    await sessions.update(session.model_copy(update={
        "parked_status": "parked", "parked_at": NOW,
        "parked_state": ToolWaitParkedState(
            outstanding_task_ids=["first", "second"], notifying_task_ids=[], event_key="tool_wait:s1:first",
            llm_messages=[], turn_no=0, started_at=NOW,
        ).to_jsonable(),
    }))
    [first] = await claim()
    assert first.entity_id == "first"
    assert await claim() == []

    row = await tasks.get("first")
    await tasks.update(row.model_copy(update={"state": _RUNNING, "claim_token": "tok"}))
    await engine.release(first, outcome=ReleaseOutcome(success=False, drop_lease=True, claim_token="tok"))

    assert (await tasks.get("first")).state is _FAILED
    assert [lease.entity_id for lease in await claim()] == ["second"]


async def test_the_next_rounds_jobs_wait_for_their_own_park(sqlite_provider):
    """A graph resume writes the next round's rows and leases while the session still carries the previous park."""
    sessions = sqlite_provider.get_storage(WorkspaceSession)
    tasks = sqlite_provider.get_storage(ToolCallTask)

    def park(*ids: str) -> dict:
        return ToolWaitParkedState(
            outstanding_task_ids=list(ids), notifying_task_ids=[], event_key=f"tool_wait:s1:{ids[0]}",
            llm_messages=[], turn_no=0, started_at=NOW,
        ).to_jsonable()

    session = WorkspaceSession(
        id="s1", workspace_id="w1", binding=AgentSessionBinding(agent_id="ag1"), status=SessionStatus.RUNNING,
        created_at=NOW, turn_no=0, parked_status="resumable", parked_at=NOW, parked_state=park("previous"),
    )
    await sessions.create(session)
    await tasks.create(ToolCallTask(
        id="next", session_id="s1", turn_no=0, tool_name="workspace__write", state=_QUEUED, record_seq=1, created_at=NOW,
    ))
    engine = InMemoryClaimEngine(adapters={ClaimKind.TOOL_CALL: _adapter(sqlite_provider)})
    await engine.upsert(ClaimKind.TOOL_CALL, "next")

    assert await engine.claim_due("w", max_count=10, kinds=[ClaimKind.TOOL_CALL]) == []

    await sessions.update(session.model_copy(update={"parked_status": "parked", "parked_state": park("next")}))
    [claimed] = await engine.claim_due("w", max_count=10, kinds=[ClaimKind.TOOL_CALL])

    assert claimed.entity_id == "next"
    assert task_is_live_for_session(await tasks.get("next"), await sessions.get("s1")) == (True, "")
