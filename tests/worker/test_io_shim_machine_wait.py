"""A turn's record writes wait a moment for a machine whose link has just dropped.

A runner redials after 1, 2, 4 and 8 s. A machine that was seen within ``ONLINE_WITHIN`` may be back in a second, so
``_WorkspaceIOShim`` asks again before it gives up; one that has been away for longer is answered at once. Only the
shim of a turn does: the API builds the same shim for a person's request, which is answered at once.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest

from primer.int.claim import ReleaseOutcome
from primer.model.runner import ONLINE_WITHIN
from primer.model.scheduler import WorkerConfig
from primer.model.workspace_refusal import MachineOfflineError
from primer.session import persistence
from primer.session.dispatch import _cancelled_record
from primer.session.persistence import WorkspaceMessageWriter
from primer.worker import io_shim
from primer.worker import pool as pool_module
from primer.worker.io_shim import _WorkspaceIOShim
from tests.session.test_dispatch import _make_lease


class _Workspace:
    state_path = ".state"

    def __init__(self) -> None:
        self.written: list[bytes] = []

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        self.written.append(line)

    async def append_state_line(self, path: str, line: bytes) -> None:
        self.written.append(line)

    async def read_file(self, path: str) -> bytes:
        return b"x\n"

    async def list_files(self, path: str) -> list:
        return []


class _Registry:
    """Raises :class:`MachineOfflineError` for the first ``misses`` asks (``None``: for ever)."""

    def __init__(self, *, misses: int | None, seen_ago: timedelta | None = timedelta(seconds=1)) -> None:
        self.workspace = _Workspace()
        self.asks = 0
        self._misses = misses
        #: When the machine was last heard from: the same at every ask until it comes back and drops again.
        self.seen = None if seen_ago is None else datetime.now(UTC) - seen_ago

    async def get_workspace(self, workspace_id: str) -> _Workspace:
        self.asks += 1
        if self._misses is None or self.asks <= self._misses:
            raise MachineOfflineError("test machine", last_seen_at=self.seen)
        return self.workspace


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(io_shim, "RECONNECT_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(io_shim, "_RECONNECT_ASK_SECONDS", 0.01)


def _shim(registry: _Registry) -> _WorkspaceIOShim:
    shim = _WorkspaceIOShim(registry, waits_for_machine=True)
    shim.register_session("s1", "w1")
    return shim


@pytest.mark.parametrize("use", [
    lambda shim: shim.append_message_line("s1", b"r\n"),
    lambda shim: shim.append_state_line("w1", "sessions/s1/turns.jsonl", b"r\n"),
    lambda shim: shim.read_state_file("w1", "sessions/s1/messages.jsonl"),
    lambda shim: shim.list_state_dir("w1", "sessions/s1"),
    lambda shim: shim.read_state_tail("w1", "sessions/s1/messages.jsonl", 100),
], ids=["message", "state-line", "read", "list", "tail"])
async def test_a_machine_back_after_two_asks_is_used(use) -> None:
    registry = _Registry(misses=2)

    await use(_shim(registry))

    assert registry.asks == 3


async def test_the_record_is_written_once() -> None:
    registry = _Registry(misses=2)

    await _shim(registry).append_message_line("s1", b"r\n")

    assert registry.workspace.written == [b"r\n"]


async def test_a_machine_that_does_not_come_back_is_offline_after_the_limit() -> None:
    registry = _Registry(misses=None)

    with pytest.raises(MachineOfflineError):
        async with asyncio.timeout(5):
            await _shim(registry).append_message_line("s1", b"r\n")

    assert registry.asks > 2


async def test_one_outage_is_waited_for_once() -> None:
    registry = _Registry(misses=None)
    shim = _shim(registry)
    with pytest.raises(MachineOfflineError):
        await shim.append_message_line("s1", b"r\n")
    waited = registry.asks

    with pytest.raises(MachineOfflineError):
        await shim.append_state_line("w1", "sessions/s1/turns.jsonl", b"r\n")

    assert registry.asks == waited + 1


async def test_a_machine_that_came_back_and_dropped_again_is_waited_for_again() -> None:
    registry = _Registry(misses=None)
    shim = _shim(registry)
    with pytest.raises(MachineOfflineError):
        await shim.append_message_line("s1", b"r\n")
    waited = registry.asks
    registry.seen = datetime.now(UTC)  # heard from since: this is another outage

    with pytest.raises(MachineOfflineError):
        await shim.append_message_line("s1", b"r\n")

    assert registry.asks > waited + 2


async def test_a_wait_its_caller_gave_up_on_is_still_the_outages_one_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Some writes of a turn's exit have a bound of their own that is shorter than the wait."""
    monkeypatch.setattr(io_shim, "RECONNECT_WAIT_SECONDS", 1.0)
    shim = _shim(_Registry(misses=None))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.7):
            await shim.append_message_line("s1", b"r\n")
    started = time.monotonic()

    with pytest.raises(MachineOfflineError):
        await shim.append_message_line("s1", b"r\n")

    assert time.monotonic() - started < 0.8


async def test_a_shim_that_was_not_asked_to_wait_answers_at_once() -> None:
    registry = _Registry(misses=None)
    shim = _WorkspaceIOShim(registry)
    shim.register_session("s1", "w1")

    with pytest.raises(MachineOfflineError):
        await shim.append_message_line("s1", b"r\n")

    assert registry.asks == 1


async def test_the_pool_gives_a_turn_a_shim_that_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[_WorkspaceIOShim] = []

    async def turn(lease, deps) -> ReleaseOutcome:
        given.append(deps.workspace_io)
        return ReleaseOutcome(success=True, drop_lease=True)

    class _Engine:
        async def release(self, lease, outcome) -> None: ...

    monkeypatch.setattr(pool_module, "run_one_session_turn", turn)
    pool = pool_module.WorkerPool(
        config=WorkerConfig(concurrency=1), scheduler=None, storage=None, workspace_registry=None,
        provider_registry=None, engine=_Engine(),
    )
    pool._worker_id = "wrk-1"

    await pool._run_engine_session(_make_lease("s1"))

    assert [shim.waits_for_machine for shim in given] == [True]


@pytest.mark.parametrize("seen_ago", [None, ONLINE_WITHIN + timedelta(seconds=1)], ids=["never-seen", "long-ago"])
async def test_a_machine_that_has_been_away_is_not_waited_for(seen_ago: timedelta | None) -> None:
    registry = _Registry(misses=None, seen_ago=seen_ago)

    with pytest.raises(MachineOfflineError):
        await _shim(registry).append_message_line("s1", b"r\n")

    assert registry.asks == 1


async def test_a_cancel_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(io_shim, "RECONNECT_WAIT_SECONDS", 60.0)
    registry = _Registry(misses=None)
    write = asyncio.ensure_future(_shim(registry).append_message_line("s1", b"r\n"))
    await asyncio.sleep(0.05)
    assert not write.done()

    write.cancel()

    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):
            await write
    assert registry.workspace.written == []


async def test_the_wait_ends_before_the_writer_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer closes on a batch unanswered for its own limit. The wait stays inside it, so the turn hears that
    the machine is offline and not that a write timed out."""
    monkeypatch.setattr(io_shim, "RECONNECT_WAIT_SECONDS", 60.0)
    monkeypatch.setattr(persistence, "_WRITE_TIMEOUT_S", 0.6)
    writer = WorkspaceMessageWriter(workspace_io=_shim(_Registry(misses=None)), session_id="s1", start_seq=0)

    with pytest.raises(MachineOfflineError):
        async with asyncio.timeout(5):
            await writer.append(_cancelled_record("test"))
            await writer.flush()
