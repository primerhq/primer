"""Tuning for every asyncpg pool built from :class:`PoolConfig`.

An idle LISTEN connection whose peer vanishes without a FIN or RST (NAT timeout, partition) never errors, so kernel TCP
keepalive (90 s with the defaults) is set by a pool ``init`` hook. asyncpg has no option for it, so the hook reaches the
private ``Connection._transport``, which tests pin. The hook never raises: an ``init`` error would fail pool creation.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import Token
from typing import Any, TypeVar

import asyncpg

from primer.coordinator.outage import TurnOutage, turn_outage
from primer.model.except_ import StorageUnreachableError
from primer.model.providers.storage import PoolConfig

logger = logging.getLogger(__name__)

InitHook = Callable[[Any], Awaitable[None]]
T = TypeVar("T")

#: What Postgres raises while it is down, restarting or shutting down.
DATABASE_DOWN: tuple[type[BaseException], ...] = (
    asyncpg.PostgresConnectionError,   # SQLSTATE 08xxx, e.g. ConnectionDoesNotExistError mid-LISTEN
    asyncpg.CannotConnectNowError,     # 57P03: the server is starting up or shutting down
    asyncpg.AdminShutdownError,        # 57P01: terminated by a shutdown or pg_terminate_backend
    asyncpg.CrashShutdownError,        # 57P02: a crash shutdown terminated the connection
)


def was_cut_off(exc: BaseException) -> bool:
    """Whether ``exc`` says that the connection of a statement was lost."""
    return isinstance(exc, (*DATABASE_DOWN, ConnectionError)) or (
        isinstance(exc, asyncpg.InterfaceError) and "connection is closed" in str(exc)
    )


def database_is_away(exc: BaseException) -> bool:
    """Whether ``exc`` says that the database cannot be reached now, not that it refused the statement. A statement
    that timed out is no such error: a slow one would make its turn run again for ever.
    """
    if isinstance(exc, TimeoutError):       # an OSError too
        return False
    return was_cut_off(exc) or isinstance(exc, (asyncpg.TooManyConnectionsError, OSError, StorageUnreachableError))


async def until_the_database_is_back(work: Callable[[], Awaitable[T]], outage: TurnOutage | None) -> T:
    """``await work()``, again while it says that the database is away, until the turn of ``outage`` is over; once
    outside a turn. Unlike ``until_reachable`` it fetches no workspace meanwhile: the caller may hold the lock that this
    needs.
    """
    delay = 0.5
    while True:
        try:
            return await work()
        except StorageUnreachableError:
            if outage is None or outage.over:
                raise
        await asyncio.sleep(delay)
        delay = min(delay * 2, 4.0)


class BoundedPool:
    """Bounds every ``acquire()`` that has no timeout of its own (asyncpg would wait for ever on a saturated pool) by
    ``PoolConfig.acquire_timeout``, raising ``TimeoutError``. Everything else goes to the wrapped pool.

    In a turn an ``acquire()`` waits for a database that is down instead (:class:`_WaitingAcquire`).
    """

    def __init__(self, pool: Any, timeout: float) -> None:
        self._pool = pool
        self._timeout = timeout

    def acquire(self, *, timeout: float | None = None):
        timeout = self._timeout if timeout is None else timeout
        outage = turn_outage.get()
        if outage is None:
            return self._pool.acquire(timeout=timeout)
        return _WaitingAcquire(self._pool, timeout, outage)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)


class _WaitingAcquire:
    """``pool.acquire()`` of a running turn: tried again while the database is away, until the turn is over.

    Nothing has been sent yet, so nothing is done twice. A turn whose lease runs out meanwhile is cancelled by its
    worker, which ends the wait. Nothing waits while it holds a connection: all of a pool's could be held by turns that
    wait for one more.
    """

    def __init__(self, pool: Any, timeout: float, outage: TurnOutage) -> None:
        self._pool = pool
        self._timeout = timeout
        self._outage = outage
        self._connection: Any = None
        self._token: Token[TurnOutage | None] | None = None

    async def _acquire(self) -> Any:
        try:
            return await self._pool.acquire(timeout=self._timeout)
        except Exception as exc:
            if not (isinstance(exc, TimeoutError) or database_is_away(exc)):
                raise
            raise StorageUnreachableError(str(exc) or "no connection in time", cause=exc) from exc

    def __await__(self):
        return until_the_database_is_back(self._acquire, self._outage).__await__()

    async def __aenter__(self) -> Any:
        self._connection = await self
        self._token = turn_outage.set(None)
        return self._connection

    async def __aexit__(self, _type: object, exc: BaseException | None, _traceback: object) -> None:
        with suppress(ValueError):          # left in another context than it was entered in
            turn_outage.reset(self._token)
        connection, self._connection = self._connection, None
        await self._pool.release(connection)
        if exc is not None and was_cut_off(exc):
            raise StorageUnreachableError(str(exc), cause=exc) from exc


def warn_unenforced_pool_options(pool_cfg: PoolConfig, *, pool_name: str) -> None:
    """Warn once about ``max_lifetime``, which nothing reads; the field stays so that a saved config still validates."""
    default = PoolConfig.model_fields["max_lifetime"].default
    if pool_cfg.max_lifetime != default:
        logger.warning(
            "%s pool: max_lifetime=%s is set but NOT enforced and has no effect (asyncpg cannot "
            "recycle connections by age, and an age limit would never reach the LISTEN connections "
            "a worker holds checked out); it is accepted only so existing configs keep validating",
            pool_name, pool_cfg.max_lifetime,
        )


def keepalive_init_hook(
    pool_cfg: PoolConfig,
    *,
    pool_name: str,
    socket_module: Any = socket,
) -> InitHook | None:
    """The pool ``init`` hook that turns TCP keepalive on, or ``None`` when it is off or this platform lacks an option
    (one warning). ``socket_module`` is a test seam.
    """
    idle = pool_cfg.tcp_keepalive_idle_seconds
    if idle == 0:
        return None
    interval = pool_cfg.tcp_keepalive_interval_seconds
    count = pool_cfg.tcp_keepalive_count

    sm = socket_module
    idle_opt = getattr(sm, "TCP_KEEPIDLE", None)
    if idle_opt is None:
        idle_opt = getattr(sm, "TCP_KEEPALIVE", None)  # macOS spells the idle option this way
    required = {
        "SO_KEEPALIVE": getattr(sm, "SO_KEEPALIVE", None),
        "TCP_KEEPIDLE": idle_opt,
        "TCP_KEEPINTVL": getattr(sm, "TCP_KEEPINTVL", None),
        "TCP_KEEPCNT": getattr(sm, "TCP_KEEPCNT", None),
    }
    missing = [name for name, value in required.items() if value is None]
    if missing:
        logger.warning(
            "%s pool: TCP keepalive is configured (tcp_keepalive_idle_seconds=%s) but this "
            "platform's socket module has no %s, so connections on this pool will not detect "
            "a peer that vanished without a FIN or RST",
            pool_name, idle, ", ".join(missing),
        )
        return None

    tcp_families = tuple(
        family for family in (getattr(sm, "AF_INET", None), getattr(sm, "AF_INET6", None))
        if family is not None
    )
    # SO_KEEPALIVE goes LAST: turned on before a timing that then fails, it would stay on with the kernel's 2 hour
    # default while the warning says it is off.
    options = (
        ("TCP_KEEPIDLE", sm.IPPROTO_TCP, idle_opt, idle),
        ("TCP_KEEPINTVL", sm.IPPROTO_TCP, sm.TCP_KEEPINTVL, interval),
        ("TCP_KEEPCNT", sm.IPPROTO_TCP, sm.TCP_KEEPCNT, count),
        ("SO_KEEPALIVE", sm.SOL_SOCKET, sm.SO_KEEPALIVE, 1),
    )
    warned = False

    def _warn_once(reason: str) -> None:
        nonlocal warned
        if warned:
            return
        warned = True
        logger.warning(
            "%s pool: could not enable TCP keepalive on a connection (%s), so it is NOT enabled "
            "there and this pool may not detect a peer that vanished without a FIN or RST; set "
            "tcp_keepalive_idle_seconds=0 to silence this",
            pool_name, reason,
        )

    async def _init(conn: Any) -> None:
        step = "reading the connection's socket"
        try:
            sock = conn._transport.get_extra_info("socket")
            if sock is None:
                _warn_once("the connection's transport exposes no socket")
                return
            if sock.family not in tcp_families:
                return  # a unix-socket connection: TCP options do not apply to it
            for name, level, option, value in options:
                step = f"setting {name}"
                sock.setsockopt(level, option, value)
        except Exception as exc:  # noqa: BLE001 - an init hook that raises fails pool creation
            _warn_once(f"{step}: {type(exc).__name__}: {exc}")

    return _init
