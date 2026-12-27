"""Delayed source."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from primer.trigger.cron import CLOCK_SKEW
from primer.trigger.sources.delayed import DelayedSource
from primer.model.trigger import (
    Trigger, DelayedTriggerConfig,
)


def _make_trigger(fire_at: datetime) -> Trigger:
    return Trigger(
        id="tr-1", slug="one-off",
        name="One-off", description=None,
        config=DelayedTriggerConfig(fire_at=fire_at),
        enabled=True, next_fire_at=fire_at,
        created_at=datetime.now(timezone.utc),
    )


def test_delayed_eligible_for_claim():
    src = DelayedSource()
    assert src.eligible_for_claim is True


def test_delayed_next_fire_at_first_compute():
    src = DelayedSource()
    fa = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    t = _make_trigger(fa)
    now = fa  # arbitrary; not used for first-compute
    # Before any fire, the next fire is just fire_at.
    assert src.compute_next_fire_at(t, now=now) == fa


@pytest.mark.parametrize(("fired_after", "armed"), [
    pytest.param(timedelta(0), False, id="fired-at-its-time"),
    pytest.param(timedelta(minutes=3), False, id="fired-late"),
    pytest.param(-CLOCK_SKEW, False, id="fired-by-a-clock-that-runs-behind"),
    pytest.param(timedelta(days=-1), True, id="test-fire-the-day-before"),
])
def test_only_a_fire_at_or_after_its_time_spends_a_delayed_trigger(fired_after: timedelta, armed: bool):
    fa = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    t = _make_trigger(fa)
    t.last_fired_at = fa + fired_after
    assert DelayedSource().compute_next_fire_at(t, now=t.last_fired_at) == (fa if armed else None)


def test_delayed_build_fire_context():
    src = DelayedSource()
    fa = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    t = _make_trigger(fa)
    ctx = src.build_fire_context(t, fired_at=fa, scheduled_for=None)
    assert ctx["kind"] == "delayed"
    assert ctx["trigger_id"] == "tr-1"
    assert ctx["trigger_slug"] == "one-off"
    assert "fired_at" in ctx
