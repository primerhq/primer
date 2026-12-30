"""A turn waits where it is while its workspace or the database is away."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from primer.coordinator.outage import (
    TurnOutage,
    cannot_be_reached,
    ends_the_turn,
    outage_wait as real_wait,
    turn_outage,
    until_reachable,
    without_waiting,
)
from primer.model.except_ import NotFoundError, StorageUnreachableError, WorkspaceUnreachableError


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests never wait for real: the next try comes at once."""
    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: 0.0)


def _turn(stop=None, revive=None):
    """A fresh outage with a list of reports; returns ``(outage, reports)``."""
    reports: list[bool] = []

    async def report(waiting: bool) -> None:
        reports.append(waiting)

    if revive is None:
        async def revive() -> None:
            return None

    outage = TurnOutage(stop=stop if stop is not None else asyncio.Event(), report=report, revive=revive)
    return outage, reports


class Flaky:
    """Raises the next of ``errors`` while there are any, else returns ``result``."""

    def __init__(self, errors: list[Exception], result: object) -> None:
        self._errors = list(errors)
        self._result = result
        self.calls = 0

    async def __call__(self) -> object:
        self.calls += 1
        if self._errors:
            raise self._errors.pop(0)
        return self._result


@contextmanager
def _in_turn(outage: TurnOutage) -> Iterator[None]:
    token = turn_outage.set(outage)
    try:
        yield
    finally:
        turn_outage.reset(token)


async def test_outside_a_turn_the_error_comes_at_once() -> None:
    work = Flaky([ConnectionResetError()], 1)
    with pytest.raises(ConnectionResetError):
        await until_reachable(work)
    assert work.calls == 1


async def test_a_turn_tries_again_until_it_answers() -> None:
    outage, reports = _turn()
    work = Flaky([WorkspaceUnreachableError("x"), StorageUnreachableError("y")], "ok")
    with _in_turn(outage):
        assert await until_reachable(work) == "ok"
    assert work.calls == 3
    assert reports == [True, False]


async def test_another_error_is_raised_at_once() -> None:
    outage, reports = _turn()
    work = Flaky([NotFoundError("gone")], 1)
    with _in_turn(outage):
        with pytest.raises(NotFoundError):
            await until_reachable(work)
    assert work.calls == 1
    assert reports == []


async def test_an_error_that_is_not_an_outage_ends_the_wait() -> None:
    outage, _reports = _turn()
    work = Flaky([ConnectionResetError(), NotFoundError("gone")], 1)
    with _in_turn(outage):
        with pytest.raises(NotFoundError):
            await until_reachable(work)
    assert work.calls == 2


async def test_later_tries_run_the_second_form() -> None:
    outage, _reports = _turn()
    work = Flaky([ConnectionResetError()], "first")
    again = Flaky([], "looked")
    with _in_turn(outage):
        assert await until_reachable(work, again=again) == "looked"
    assert work.calls == 1
    assert again.calls == 1


async def test_the_workspace_is_fetched_before_each_try() -> None:
    revived = 0

    async def revive() -> None:
        nonlocal revived
        revived += 1

    outage, _reports = _turn(revive=revive)
    work = Flaky([ConnectionResetError(), ConnectionResetError()], "ok")
    with _in_turn(outage):
        assert await until_reachable(work) == "ok"
    assert revived == 2


async def test_a_failing_fetch_counts_as_the_outage() -> None:
    fetched = 0

    async def revive() -> None:
        nonlocal fetched
        fetched += 1
        if fetched == 1:
            raise WorkspaceUnreachableError("not yet")

    outage, _reports = _turn(revive=revive)
    work = Flaky([ConnectionResetError()], "ok")
    with _in_turn(outage):
        assert await until_reachable(work) == "ok"
    assert work.calls == 2


async def test_stop_ends_the_wait_with_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: 60.0)
    stop = asyncio.Event()
    outage, reports = _turn(stop=stop)
    work = Flaky([ConnectionResetError()], "ok")
    with _in_turn(outage):
        task = asyncio.ensure_future(until_reachable(work))
        await asyncio.sleep(0.01)
        stop.set()
        with pytest.raises(ConnectionResetError):
            await task
    assert reports == [True]


async def test_the_end_of_the_turn_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: 60.0)
    outage, reports = _turn()
    work = Flaky([ConnectionResetError()], "ok")
    with _in_turn(outage):
        task = asyncio.ensure_future(until_reachable(work))
        await asyncio.sleep(0.01)
        outage.end()
        with pytest.raises(ConnectionResetError):
            await task
    assert reports == [True]


async def test_after_the_end_a_failure_is_raised_at_once() -> None:
    outage, reports = _turn()
    outage.end()
    work = Flaky([ConnectionResetError()], "ok")
    with _in_turn(outage):
        with pytest.raises(ConnectionResetError):
            await until_reachable(work)
    assert work.calls == 1
    assert reports == []


async def test_parallel_waits_are_reported_once() -> None:
    outage, reports = _turn()
    short = Flaky([ConnectionResetError()], "ok")
    long = Flaky([ConnectionResetError(), ConnectionResetError(), ConnectionResetError()], "ok")
    with _in_turn(outage):
        await asyncio.gather(until_reachable(short), until_reachable(long))
    assert reports == [True, False]


def test_a_closed_writer_is_not_an_outage() -> None:
    err = WorkspaceUnreachableError("closed")
    err.final = True  # type: ignore[attr-defined]
    assert not cannot_be_reached(err)


def test_the_wait_grows_to_five_minutes() -> None:
    assert 5 <= real_wait(1) <= 10
    assert 150 <= real_wait(20) <= 300


async def test_a_workspace_that_cannot_be_fetched_counts_as_one_more_failure() -> None:
    revived = 0

    async def revive() -> None:
        nonlocal revived
        revived += 1
        if revived == 1:
            raise WorkspaceUnreachableError("no")

    outage, _reports = _turn(revive=revive)
    work = Flaky([ConnectionResetError()], "ok")
    async with asyncio.timeout(10):
        with _in_turn(outage):
            assert await until_reachable(work) == "ok"
    assert revived == 2
    assert work.calls == 2


async def test_a_stop_cuts_a_slow_fetch_short() -> None:
    stop = asyncio.Event()
    cut = asyncio.Event()

    async def revive() -> None:
        asyncio.get_running_loop().call_later(0.05, stop.set)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cut.set()
            raise

    outage, _reports = _turn(stop=stop, revive=revive)
    work = Flaky([ConnectionResetError()], "ok")
    async with asyncio.timeout(10):
        with _in_turn(outage):
            with pytest.raises(ConnectionResetError):
                await until_reachable(work)
    assert cut.is_set()
    assert work.calls == 1


async def test_a_fetch_starts_no_outage_of_its_own() -> None:
    seen: list[TurnOutage | None] = []

    async def revive() -> None:
        seen.append(turn_outage.get())

    outage, _reports = _turn(revive=revive)
    work = Flaky([ConnectionResetError()], "ok")
    async with asyncio.timeout(10):
        with _in_turn(outage):
            await until_reachable(work)
            assert turn_outage.get() is outage
    assert seen == [None]


async def test_what_is_told_about_an_outage_is_not_waited_for() -> None:
    told: list[tuple[bool, TurnOutage | None, bool]] = []

    async def report(waiting: bool) -> None:
        told.append((waiting, turn_outage.get(), outage.waiting))

    async def revive() -> None:
        return None

    outage = TurnOutage(stop=asyncio.Event(), report=report, revive=revive)
    async with asyncio.timeout(10):
        with _in_turn(outage):
            await until_reachable(Flaky([ConnectionResetError()], "ok"))
    assert told == [(True, None, True), (False, None, True)]
    assert not outage.waiting


async def test_an_error_that_may_not_be_waited_for_is_raised_at_once() -> None:
    outage, reports = _turn()
    work = Flaky([ConnectionResetError()], "ok")
    with _in_turn(outage), pytest.raises(ConnectionResetError):
        await until_reachable(work, unless=ConnectionResetError)
    assert (work.calls, reports) == (1, [])


async def test_nothing_waits_while_it_holds_what_others_need() -> None:
    outage, reports = _turn()
    work = Flaky([ConnectionResetError()], "ok")
    with _in_turn(outage):
        with without_waiting(), pytest.raises(ConnectionResetError):
            await until_reachable(work)
        assert turn_outage.get() is outage
    assert (work.calls, reports) == (1, [])


async def test_what_ends_a_turn_is_no_failure_of_its_work() -> None:
    stop = asyncio.Event()
    outage, _reports = _turn(stop=stop)
    closed = ConnectionResetError()
    closed.final = True
    assert ends_the_turn(StorageUnreachableError("cut off"))
    assert not ends_the_turn(ConnectionResetError())        # no turn
    with _in_turn(outage):
        assert not ends_the_turn(closed)
        stop.set()
        assert ends_the_turn(closed) and ends_the_turn(ConnectionResetError())
        assert not ends_the_turn(ValueError("wrong"))
