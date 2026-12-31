"""A database that is away is told apart from one that refused the statement."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import asyncpg
import pytest

from primer.coordinator.outage import TurnOutage, ends_the_turn, turn_outage
from primer.model.api_token import ApiToken
from primer.model.except_ import ConflictError, ProviderError, ServerError, StorageUnreachableError
from primer.storage._pg_pool import BoundedPool
from primer.storage.postgres import PostgresStorage, _wrap_content_error
from primer.storage.sealing import Sealer

AWAY = [
    asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    asyncpg.CannotConnectNowError("the database system is starting up"),
    asyncpg.AdminShutdownError("terminating connection due to administrator command"),
    asyncpg.CrashShutdownError("crash"),
    asyncpg.TooManyConnectionsError("sorry, too many clients already"),
    asyncpg.InterfaceError("cannot perform operation: connection is closed"),
    ConnectionRefusedError("refused"),
    OSError("Multiple exceptions: [Errno 111] Connect call failed"),
]


def _wrapped(exc):
    return [PostgresStorage._wrap_db_error(None, exc), _wrap_content_error(exc, op="get")]


@pytest.mark.parametrize("exc", AWAY, ids=lambda e: type(e).__name__)
def test_away(exc):
    for wrapped in _wrapped(exc):
        assert isinstance(wrapped, StorageUnreachableError)
        assert wrapped.cause is exc


def test_a_statement_that_timed_out_is_not_away():
    """A slow one would make its turn run again for ever."""
    for wrapped in _wrapped(TimeoutError()):
        assert type(wrapped) is ProviderError


def test_a_refused_statement_is_not_away():
    exc = asyncpg.UndefinedTableError("no table")
    for wrapped in _wrapped(exc):
        assert type(wrapped) is ServerError


def test_a_taken_id_stays_a_conflict():
    exc = asyncpg.UniqueViolationError("dup")
    for wrapped in _wrapped(exc):
        assert type(wrapped) is ConflictError


def test_a_misused_connection_is_not_away():
    exc = asyncpg.InterfaceError("cannot perform operation: another operation is in progress")
    for wrapped in _wrapped(exc):
        assert type(wrapped) is ProviderError


class _Acquire:
    """Awaited or entered, as asyncpg's is."""

    def __init__(self, pool: _Pool) -> None:
        self.pool = pool

    def __await__(self):
        return self.pool.take().__await__()

    async def __aenter__(self) -> object:
        return await self.pool.take()

    async def __aexit__(self, *_: object) -> None:
        await self.pool.release(self.pool.connection)


class _Pool:
    """Raises the next of ``errors`` at each ``acquire`` while there are any (``None`` is none), then lends
    ``connection``.
    """

    def __init__(self, *errors: Exception | None, connection: object = None) -> None:
        self.errors = list(errors)
        self.connection = connection
        self.held = 0

    def acquire(self, *, timeout: float) -> _Acquire:
        return _Acquire(self)

    async def take(self) -> object:
        if self.errors and (error := self.errors.pop(0)) is not None:
            raise error
        self.held += 1
        return self.connection

    async def release(self, _connection: object) -> None:
        self.held -= 1


@pytest.fixture
async def in_a_turn(monkeypatch):
    async def nothing(*_: object) -> None:
        return None

    async def at_once(_seconds: float) -> None:
        return None

    monkeypatch.setattr("primer.storage._pg_pool.asyncio.sleep", at_once)
    outage = TurnOutage(stop=asyncio.Event(), report=nothing, revive=nothing)

    def enter() -> TurnOutage:          # called in the test, whose context is not the fixture's
        turn_outage.set(outage)
        return outage

    return enter


async def test_a_turn_waits_for_a_connection(in_a_turn):
    outage = in_a_turn()
    pool = _Pool(ConnectionRefusedError("refused"), TimeoutError())
    async with BoundedPool(pool, 1.0).acquire():
        assert pool.held == 1
        assert turn_outage.get() is None        # it holds one: a second acquire in here does not wait
    assert pool.held == 0
    assert turn_outage.get() is outage


async def test_a_statement_that_is_cut_off_is_told_as_a_database_that_is_away(in_a_turn):
    in_a_turn()
    pool = _Pool()
    with pytest.raises(StorageUnreachableError):
        async with BoundedPool(pool, 1.0).acquire():
            raise asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")
    with pytest.raises(asyncpg.UndefinedTableError):
        async with BoundedPool(pool, 1.0).acquire():
            raise asyncpg.UndefinedTableError("no table")
    assert pool.held == 0


NO_CONNECTION = pytest.mark.parametrize("error", [ConnectionRefusedError("refused"), TimeoutError()], ids=["refused", "none-in-time"])


@NO_CONNECTION
@pytest.mark.parametrize("over_before", [True, False], ids=["over-before", "over-meanwhile"])
async def test_a_turn_that_is_over_does_not_wait_for_a_connection(in_a_turn, error, over_before):
    """And its Stop lands: the error is no failure of the work."""
    outage = in_a_turn()
    if over_before:
        outage.end()
    acquiring = BoundedPool(_Pool(error), 1.0).acquire()
    outage.end()
    with pytest.raises(StorageUnreachableError) as raised:
        await acquiring
    assert ends_the_turn(PostgresStorage._wrap_db_error(None, raised.value))


def _storage(pool: _Pool) -> PostgresStorage:
    provider = SimpleNamespace(schema="public", acquire_timeout=1.0, pool=BoundedPool(pool, 1.0), sealer=Sealer())
    return PostgresStorage(provider, ApiToken)  # type: ignore[arg-type]


async def test_a_read_that_is_cut_off_in_a_turn_stays_an_outage_through_the_storage(in_a_turn):
    in_a_turn()

    class _Cut:
        async def fetchrow(self, *_: object) -> None:
            raise asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")

    storage = _storage(_Pool(connection=_Cut()))
    storage._table_ensured = True
    with pytest.raises(StorageUnreachableError):
        await storage.get("a")


class _Empty:
    """A connection of a database that holds nothing."""

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, *_: object, **__: object) -> str:
        return "OK"

    async def fetch(self, *_: object) -> list[object]:
        return []

    async def fetchrow(self, *_: object) -> None:
        return None


@NO_CONNECTION
async def test_the_first_use_of_a_table_waits_without_its_lock(monkeypatch, error):
    """Who holds a connection may wait for that lock, and this one for a connection. The workspace is not fetched
    meanwhile: whoever asked may hold the lock which that needs.
    """
    storage = _storage(pool := _Pool(error, error, connection=_Empty()))
    held: list[bool] = []

    async def wait(_seconds: float) -> None:
        held.append(storage._ensure_lock.locked())

    async def never(*_: object) -> None:
        raise AssertionError("the workspace was fetched")

    monkeypatch.setattr("primer.storage._pg_pool.asyncio.sleep", wait)
    turn_outage.set(TurnOutage(stop=asyncio.Event(), report=never, revive=never))
    assert await storage.get("a") is None
    assert storage._table_ensured and pool.held == 0
    assert held == [False, False]


async def test_a_slow_statement_of_a_first_use_is_not_an_outage():
    class _Slow(_Empty):
        async def execute(self, *_: object, **__: object) -> str:
            raise TimeoutError

    with pytest.raises(ProviderError) as raised:
        await _storage(_Pool(connection=_Slow())).get("a")
    assert type(raised.value) is ProviderError
    with pytest.raises(ProviderError) as raised:
        await _storage(_Pool(connection=_Slow()))._build_unique_indexes({})
    assert type(raised.value) is ProviderError


@NO_CONNECTION
async def test_a_missing_index_is_built_once_the_database_is_back(in_a_turn, error):
    in_a_turn()
    ran: list[str] = []

    class _WithoutIt(_Empty):
        async def fetch(self, *_: object) -> list[object]:
            return [{"name": "apitoken_pkey", "valid": True}]

        async def execute(self, statement: str, *_: object, **__: object) -> str:
            ran.append(statement)
            return "OK"

    storage = _storage(_Pool(None, error, connection=_WithoutIt()))
    await storage._ensure_table()
    assert storage._table_ensured
    assert any("CREATE UNIQUE INDEX" in statement for statement in ran)


@pytest.mark.usefixtures("in_a_turn")       # for its sleep, which takes no time
@pytest.mark.parametrize(
    "run", [lambda storage: storage._ensure_table_once(), lambda storage: storage._build_unique_indexes({})], ids=["table", "index"],
)
async def test_no_connection_after_a_deadlock_is_no_slow_statement(run):
    class _Deadlocked(_Empty):
        async def execute(self, *_: object, **__: object) -> str:
            raise asyncpg.DeadlockDetectedError("deadlock detected")

    with pytest.raises(StorageUnreachableError):
        await run(_storage(_Pool(None, TimeoutError(), connection=_Deadlocked())))
