"""Draining streams and waiting for a condition."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

from primer.model.yield_ import YieldToWorker


async def drain(it):
    return [ev async for ev in it]


async def aiter_items(items: list) -> AsyncIterator:
    for item in items:
        yield item


async def async_return(value):
    return value


async def run_until_yield(it):
    try:
        async for _ev in it: pass
    except YieldToWorker as exc:
        return exc
    return None


async def wait_until(predicate, message: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, message
        await asyncio.sleep(0.02)


async def until_happened(condition, what: str) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never happened: {what}")


async def watch_loop_gaps(body):
    gaps = [0.0]
    state = {"stop": False}

    async def ticker() -> None:
        last = time.perf_counter()
        while not state["stop"]:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    started = time.perf_counter()
    try:
        result = await body()
    finally:
        elapsed = time.perf_counter() - started
        state["stop"] = True
        await task
    return max(gaps), result, elapsed
