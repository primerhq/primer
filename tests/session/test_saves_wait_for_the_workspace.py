"""What a turn saves is saved once, however often its workspace went away under the save."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from primer.coordinator import outage as outage_module
from primer.coordinator.outage import TurnOutage, turn_outage
from primer.agent.workspace_executor import WorkspaceAgentExecutor
from primer.workspace.runtime.runtime_client import ConnectionLost
from primer.workspace.sandbox.state import SandboxStateRepo
from tests.workspace.test_state_rotation_sandbox import SID, Runtime, STATE, add, line


@pytest.fixture(autouse=True)
def _instant_waits(monkeypatch):
    monkeypatch.setattr(outage_module, "outage_wait", lambda failures: 0.0)
    yield


async def _in_a_turn(work):
    async def nothing(*_: object) -> None:
        return None

    token = turn_outage.set(TurnOutage(stop=asyncio.Event(), report=nothing, revive=nothing))
    try:
        async with asyncio.timeout(20):
            return await work
    finally:
        turn_outage.reset(token)


class _Dropping(Runtime):
    """The sandbox's runtime with answers that go missing: ``drops`` decides, one per ``state_commit``, whether the
    commit landed before the connection dropped; ``read_drops`` makes that many ``state_read``s drop.
    """

    def __init__(self) -> None:
        super().__init__()
        self.drops: list[bool] = []
        self.read_drops = 0

    async def state_commit(self, *, files, deletes, message, allow_empty=False) -> str:
        if self.drops:
            landed = self.drops.pop(0)
            if landed:
                await super().state_commit(files=files, deletes=deletes, message=message, allow_empty=allow_empty)
            raise ConnectionLost("no answer")
        return await super().state_commit(files=files, deletes=deletes, message=message, allow_empty=allow_empty)

    async def state_read(self, paths: list[str]):
        if self.read_drops > 0:
            self.read_drops -= 1
            raise ConnectionLost("no answer")
        return await super().state_read(paths)


def _repo(runtime) -> SandboxStateRepo:
    repo = SandboxStateRepo(runtime, state_path=STATE, workspace_id="w")
    repo._agent_by_session[SID] = "agent"  # noqa: SLF001 -- as ``make()`` does
    return repo


def _executor(repo):
    async def commit_state(**kw):
        return await repo.commit(SID, **kw)

    return SimpleNamespace(_session=SimpleNamespace(_state=repo, session_id=SID, commit_state=commit_state))


@pytest.mark.parametrize("landed", [True, False])
async def test_a_history_rewrite_adds_its_lines_once(landed):
    runtime = _Dropping()
    repo = _repo(runtime)
    await add(repo, line(1))                      # drops is still empty: the first line lands
    runtime.drops = [landed, landed]              # the rewrite's two commits answer "no answer"

    await _in_a_turn(WorkspaceAgentExecutor._rewrite_log(_executor(repo), summary="turn", op="message", new_lines=line(2)))

    assert runtime.files[f"sessions/{SID}/messages.jsonl"] == line(1) + line(2)


async def test_outside_a_turn_a_lost_save_raises():
    runtime = _Dropping()
    repo = _repo(runtime)
    runtime.drops = [False]                       # no turn: the lost answer raises at once

    with pytest.raises(ConnectionLost):
        await WorkspaceAgentExecutor._rewrite_log(_executor(repo), summary="turn", op="message", new_lines=line(1))


async def test_reads_and_whole_file_commits_wait():
    runtime = _Dropping()
    repo = _repo(runtime)
    runtime.read_drops = 2
    assert await _in_a_turn(repo.read_state_file("graphs/g/state.json")) is None

    runtime.drops = [True, False]                 # the commit lands, then its answer is lost; the retry waits it out
    sha = await _in_a_turn(repo.commit_arbitrary(summary="s", files={"graphs/g/state.json": "{}"}, trailers={}))
    assert sha
    assert "graphs/g/state.json" in runtime.files
