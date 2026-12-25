"""Current and fixed instants, and a clock a test moves by hand."""

from __future__ import annotations

from datetime import UTC, datetime, timezone


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def june_instant() -> datetime:
    return datetime(2026, 6, 5, 10, 0, 0, tzinfo=timezone.utc)


def august_instant() -> datetime:
    return datetime(2026, 8, 16, 10, 0, 0, tzinfo=UTC)


class SteppedClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now
