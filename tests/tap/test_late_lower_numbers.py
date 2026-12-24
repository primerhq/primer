"""A record with a lower number can land after a higher one (tool jobs in two processes): a reader at a byte offset delivers it."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import primer.api.routers.tap as tap_mod
from primer.tap.cursor import TapCursor
from primer.tap.reader import read_batch
from primer.tap.router import WorkspaceTick
from primer.tap.selector import TapSelector
from tests.tap.sse_fakes import IO, Router, Sess, Store, line, seqs_of
from tests.tap.test_reader import _NOW, _FakeWorkspaceIO, _line, _msg_path, _Provider, _seed_session

MID = datetime(2026, 3, 1, tzinfo=timezone.utc)


async def _take(gen):
    return await asyncio.wait_for(gen.__anext__(), 2)


async def test_the_live_stream_delivers_a_lower_number_that_lands_late_once(monkeypatch):
    monkeypatch.setattr(tap_mod, "_KEEPALIVE_INTERVAL_S", 0.1)
    io = IO({"s1": (line(1, "user_input") + line(3, "done")).encode()})
    router = Router()
    gen = tap_mod._stream_tap(
        router=router, sessions_storage=Store([Sess("s1", last_seq=3)]), workspace_io=io, workspace_id="w",
        selector=TapSelector(), cursor=TapCursor(seqs={"s1": 1}, known_as_of=MID), had_cursor=True,
    )
    assert seqs_of([await _take(gen)]) == [3]

    io.logs["s1"] += line(2, "tool_result").encode()
    router.tick.q.put_nowait(WorkspaceTick(session_id="s1", seq=2))
    assert seqs_of([await _take(gen)]) == [2]

    router.tick.q.put_nowait(WorkspaceTick(session_id="s1", seq=2))
    assert await _take(gen) == ": keepalive\n\n"
    await gen.aclose()


async def test_a_drain_delivers_a_lower_number_that_lands_late_once():
    provider, io = _Provider(), _FakeWorkspaceIO()
    await _seed_session(provider.store, "s1", agent_id="ag1")
    io.write(_msg_path("s1"), _line(1, "user_input") + _line(3, "done"))

    async def _drain(cursor):
        events, cursor = await read_batch(
            provider, io, workspace_id="ws-1", selector=TapSelector(), cursor=cursor, limit=100,
        )
        return [event.seq for event in events], cursor

    seqs, cursor = await _drain(TapCursor(seqs={}, known_as_of=_NOW))
    assert seqs == [1, 3]
    io.append(_msg_path("s1"), _line(2, "tool_result"))
    seqs, cursor = await _drain(cursor)
    assert seqs == [2]
    seqs, cursor = await _drain(cursor)
    assert seqs == []
