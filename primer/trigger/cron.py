"""Timezone-aware cron helpers: pure, no I/O."""

from __future__ import annotations
from datetime import datetime, timedelta, timezone
from collections.abc import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter


class CronInvalid(ValueError):
    pass


class TimezoneInvalid(ValueError):
    pass


def validate_cron(expr: str) -> None:
    """Raise CronInvalid if the expression isn't a valid cron."""
    if not isinstance(expr, str) or not expr.strip():
        raise CronInvalid("cron expression must be a non-empty string")
    if not croniter.is_valid(expr):
        raise CronInvalid(f"invalid cron expression: {expr!r}")


def validate_timezone(tz: str) -> None:
    """Raise TimezoneInvalid if the IANA timezone name is unknown."""
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise TimezoneInvalid(f"invalid timezone: {tz!r}") from exc


def _runs_once_in_a_repeated_hour(cron_expr: str) -> bool:
    """Whether ``cron_expr`` has a fixed hour, which classic cron runs once when clocks fall back and an hour repeats.

    A plain number, list or range (``30 1 * * *``) runs in the first pass only; ``*``, ``*/2`` and ``@hourly`` run in both.
    """
    fields = cron_expr.split()
    if len(fields) == 1:  # an alias: only @hourly recurs within the day
        return fields[0].lower() != "@hourly"
    hour = fields[1]
    return "*" not in hour and "/" not in hour


def _is_second_pass(local: datetime) -> bool:
    """Whether ``local`` (a zone-aware datetime from ``astimezone``) is the second pass of a wall-clock time that clocks fall back across."""
    return local.fold == 1 and local.replace(fold=0).utcoffset() != local.utcoffset()


def next_fire_at(
    cron_expr: str,
    tz_name: str,
    *,
    after: datetime,
) -> datetime:
    """The next occurrence strictly after ``after``: evaluated in ``tz_name``, returned in UTC."""
    validate_cron(cron_expr)
    validate_timezone(tz_name)
    tz = ZoneInfo(tz_name)
    base_local = after.astimezone(tz)
    it = croniter(cron_expr, base_local)
    skip_repeat = _runs_once_in_a_repeated_hour(cron_expr)
    while True:
        nxt_local = it.get_next(datetime)
        # croniter returns naive in some versions when given naive input; coerce.
        if nxt_local.tzinfo is None:
            nxt_local = nxt_local.replace(tzinfo=tz)
        nxt_utc = nxt_local.astimezone(timezone.utc)
        # A fixed-hour job already ran in the first pass of a repeated wall-clock time: not again in the second.
        if skip_repeat and _is_second_pass(nxt_utc.astimezone(tz)):
            continue
        return nxt_utc


def iter_missed_fires(
    cron_expr: str,
    tz_name: str,
    *,
    from_: datetime,
    now: datetime,
    limit: int = 64,
) -> Iterator[datetime]:
    """Every occurrence in ``(from_, now]``, at most ``limit``; used by ``catchup='all'``."""
    validate_cron(cron_expr)
    validate_timezone(tz_name)
    tz = ZoneInfo(tz_name)
    base_local = from_.astimezone(tz)
    it = croniter(cron_expr, base_local)
    skip_repeat = _runs_once_in_a_repeated_hour(cron_expr)
    emitted = 0
    while emitted < limit:
        nxt_local = it.get_next(datetime)
        if nxt_local.tzinfo is None:
            nxt_local = nxt_local.replace(tzinfo=tz)
        nxt_utc = nxt_local.astimezone(timezone.utc)
        if nxt_utc > now:
            return
        if skip_repeat and _is_second_pass(nxt_utc.astimezone(tz)):
            continue
        yield nxt_utc
        emitted += 1


def previous_fire_at(
    cron_expr: str,
    tz_name: str,
    *,
    at_or_before: datetime,
) -> datetime:
    """The latest occurrence at or before ``at_or_before``, in UTC (evaluated in ``tz_name``).

    ``croniter.get_prev`` is strictly before its start, so the start is nudged a microsecond: a tick is its own answer.
    """
    validate_cron(cron_expr)
    validate_timezone(tz_name)
    tz = ZoneInfo(tz_name)
    base_local = (at_or_before + timedelta(microseconds=1)).astimezone(tz)
    it = croniter(cron_expr, base_local)
    skip_repeat = _runs_once_in_a_repeated_hour(cron_expr)
    while True:
        prev_local = it.get_prev(datetime)
        if prev_local.tzinfo is None:
            prev_local = prev_local.replace(tzinfo=tz)
        prev_utc = prev_local.astimezone(timezone.utc)
        if skip_repeat and _is_second_pass(prev_utc.astimezone(tz)):
            continue
        return prev_utc


#: The most missed ticks one claim of a ``catchup: all`` trigger replays (the oldest first), besides the due tick.
CATCHUP_LIMIT = 64

#: How far a claim's tick may be ahead of the worker's clock and still fire: the engine claims on the database's clock.
CLOCK_SKEW = timedelta(seconds=5)


def scheduled_ticks_to_fire(
    cron_expr: str,
    tz_name: str,
    *,
    catchup: str,
    first_unfired: datetime | None,
    now: datetime,
    limit: int = CATCHUP_LIMIT,
    skew: timedelta = CLOCK_SKEW,
) -> list[datetime]:
    """The ticks one claim of a ``scheduled`` trigger fires, oldest first: the missed ones ``catchup`` keeps, then the due one.

    ``first_unfired`` (``next_fire_at``, recomputed after each fire and on create and update) is the first tick no claim fired.
    Due: the latest tick at or before the claim, fired once in every policy; ``[]`` if ``first_unfired`` is over ``skew`` ahead.
    Missed: ``first_unfired`` up to the due tick; ``none`` fires none, ``one`` the latest, ``all`` at most ``limit``, oldest first.
    """
    if first_unfired is not None and first_unfired > now + skew:
        return []
    claim_at = now if first_unfired is None else max(now, first_unfired)
    due = previous_fire_at(cron_expr, tz_name, at_or_before=claim_at)
    if first_unfired is None or first_unfired >= due or catchup == "none":
        return [due]
    if catchup == "one":
        latest_missed = previous_fire_at(cron_expr, tz_name, at_or_before=due - timedelta(microseconds=1))
        return [latest_missed, due] if latest_missed >= first_unfired else [due]
    missed: list[datetime] = []
    tick = next_fire_at(cron_expr, tz_name, after=first_unfired - timedelta(microseconds=1))
    while tick < due and len(missed) < limit:
        missed.append(tick)
        tick = next_fire_at(cron_expr, tz_name, after=tick)
    return [*missed, due]


__all__ = [
    "CATCHUP_LIMIT",
    "CLOCK_SKEW",
    "CronInvalid",
    "TimezoneInvalid",
    "validate_cron",
    "validate_timezone",
    "next_fire_at",
    "iter_missed_fires",
    "previous_fire_at",
    "scheduled_ticks_to_fire",
]
