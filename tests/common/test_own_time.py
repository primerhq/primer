"""The clock that stands still: work off the clock does not use up the limit, and what was left is left after."""

from __future__ import annotations

import asyncio

import pytest

from primer.common.own_time import off_the_clock


async def test_work_off_the_clock_may_take_longer_than_the_limit():
    async with asyncio.timeout(0.2) as clock:
        assert await off_the_clock(clock, asyncio.sleep(0.5, "done")) == "done"


async def test_the_limit_holds_again_after_it():
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2) as clock:
            await off_the_clock(clock, asyncio.sleep(0.5))
            await asyncio.sleep(30)


async def test_an_error_off_the_clock_passes_through():
    async def breaks():
        raise ValueError("no")

    async with asyncio.timeout(5) as clock:
        left = clock.when()
        with pytest.raises(ValueError, match="no"):
            await off_the_clock(clock, breaks())
        assert clock.when() >= left


async def test_a_block_without_a_limit_stays_without_one():
    async with asyncio.timeout(None) as clock:
        await off_the_clock(clock, asyncio.sleep(0))
        assert clock.when() is None
