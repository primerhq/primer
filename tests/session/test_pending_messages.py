"""Deferred-steer queue.

The M5 routing rule: asyncio_mode=auto, so async tests need no marker.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from primer.model.workspace_session import (
    AgentSessionBinding,
    PeerAttribution,
    PendingSessionMessage,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.pending_messages import (
    realize_next_pending,
    store_pending_steer,
)
from tests.conftest import _InMemoryStorage


class _PendingStorage:
    def __init__(self):
        self.rows: dict[str, PendingSessionMessage] = {}

    async def create(self, row):
        self.rows[row.id] = row
        return row

    async def get(self, rid):
        return self.rows.get(rid)

    async def delete(self, rid):
        self.rows.pop(rid, None)

    async def find(self, predicate, page, *, order_by=None):
        items = sorted(self.rows.values(), key=lambda r: (r.enqueued_at, r.id))

        class _P:
            pass

        p = _P()
        p.items = items[page.offset : page.offset + page.length]
        return p


class _SP:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def __init__(self):
        self.pending = _PendingStorage()
        # A dropped message's record reserves its seq on the session row, so the provider also serves the session
        # storage.
        self.sessions = _InMemoryStorage(WorkspaceSession)

    def get_storage(self, cls):
        assert cls in (PendingSessionMessage, WorkspaceSession)
        return self.pending if cls is PendingSessionMessage else self.sessions


def _row(session_id: str = "sess-1") -> WorkspaceSession:
    return WorkspaceSession(
        id=session_id,
        workspace_id="ws-1",
        binding=AgentSessionBinding(agent_id="a1"),
        status=SessionStatus.RUNNING,
        created_at=datetime.now(UTC),
    )


async def test_store_creates_seqless_row():
    sp = _SP()
    row = await store_pending_steer(
        storage_provider=sp,
        session=_row("sess-1"),
        text="later please",
    )
    assert row.session_id == "sess-1"
    assert row.parts == [{"type": "text", "text": "later please"}]
    assert row.id in sp.pending.rows


async def test_realize_takes_oldest_single_row_and_wakes(monkeypatch):
    """Exactly one row per checkpoint keeps user_input:terminal 1:1."""
    sp = _SP()
    await store_pending_steer(
        storage_provider=sp, session=_row("s"), text="first",
    )
    await store_pending_steer(
        storage_provider=sp, session=_row("s"), text="second",
    )

    woken = []

    async def _fake_wake(**kw):
        woken.append(kw["instruction"])

    monkeypatch.setattr(
        "primer.session.pending_messages.wake_session",
        _fake_wake,
    )
    did = await realize_next_pending(
        storage_provider=sp,
        workspace_id="ws-1",
        session_id="s",
        wake_deps=object(),
    )
    assert did is True
    assert woken == ["first"]
    assert len(sp.pending.rows) == 1  # second still queued


async def test_realize_empty_returns_false():
    sp = _SP()
    did = await realize_next_pending(
        storage_provider=sp,
        workspace_id="ws-1",
        session_id="s",
        wake_deps=object(),
    )
    assert did is False


async def test_textless_row_is_reaped_without_waking(monkeypatch):
    """A parts-less entry must not wake a turn with an empty instruction."""
    sp = _SP()
    row = await store_pending_steer(
        storage_provider=sp,
        session=_row("s"),
        text="x",
    )
    sp.pending.rows[row.id] = row.model_copy(update={"parts": []})

    woken = []

    async def _fake_wake(**kw):
        woken.append(kw["instruction"])

    monkeypatch.setattr(
        "primer.session.pending_messages.wake_session",
        _fake_wake,
    )
    did = await realize_next_pending(
        storage_provider=sp,
        workspace_id="ws-1",
        session_id="s",
        wake_deps=object(),
    )
    assert did is False


class _FakeWorkspace:
    def __init__(self) -> None:
        self.message_lines: list[bytes] = []

    async def append_message_line(self, session_id, line):
        self.message_lines.append(line)


class _FakeRegistry:
    def __init__(self, ws) -> None:
        self._ws = ws

    async def get_workspace(self, wid):
        return self._ws


def _decode_records(ws):
    import json

    records = []
    for blob in ws.message_lines:
        for line in blob.decode().splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def _peer() -> dict:
    return PeerAttribution(from_session_id="ses-a", from_workspace_id="ws-1", from_agent_id="planner").as_attribution()


def _peer_text(label: str) -> str:
    return f"[from session ses-a (agent planner)]\n{label}"


def _seed(sp, rows) -> None:
    """Queue ``rows``, oldest first, as ``(text, attribution)`` pairs, directly and at strictly increasing times in the
    past: which row is the oldest must never depend on the clock the test runs at."""
    base = datetime.now(UTC) - timedelta(hours=1)
    for i, (text, attribution) in enumerate(rows):
        ts = base + timedelta(seconds=i)
        row = PendingSessionMessage(
            id=f"s:pending:{ts.isoformat()}:{i:08x}", session_id="s", parts=[{"type": "text", "text": text}],
            attribution=attribution, enqueued_at=ts, created_at=ts,
        )
        sp.pending.rows[row.id] = row


def _queued_texts(sp) -> list[str]:
    ordered = sorted(sp.pending.rows.values(), key=lambda r: (r.enqueued_at, r.id))
    return [p["text"] for row in ordered for p in row.parts]


def _dropped(ws) -> list[dict]:
    return [
        r["payload"] for r in _decode_records(ws) if r["kind"] == "pause_superseded" and r["payload"]["action"] == "dropped"
    ]


async def _session_with(sp, rows) -> WorkspaceSession:
    session = _row("s")
    await sp.sessions.create(session)
    _seed(sp, rows)
    return session


async def test_the_queue_keeps_every_message():
    sp = _SP()
    for i in range(120):
        await store_pending_steer(storage_provider=sp, session=_row("s"), text=f"msg-{i}", attribution=_peer() if i % 2 else None)
    assert len(sp.pending.rows) == 120


# ---- a queued peer message the session refuses is dropped, never lost silently, never blocks the rows behind it ----


def _wake_deps(ws):
    return SimpleNamespace(workspace_registry=_FakeRegistry(ws), event_bus=None)


async def test_a_peer_row_the_wake_refuses_as_cancelled_is_dropped_with_a_record_and_the_next_row_is_realized(monkeypatch):
    from primer.session.enqueue import OnlyAPersonReopens

    sp, ws = _SP(), _FakeWorkspace()
    await _session_with(sp, [(_peer_text("p1"), _peer()), ("q", None), (_peer_text("p2"), _peer())])
    woken = []

    async def _wake(**kw):
        if kw["peer"] is not None:
            raise OnlyAPersonReopens("cancelled")
        woken.append(kw["instruction"])

    monkeypatch.setattr("primer.session.pending_messages.wake_session", _wake)
    did = await realize_next_pending(storage_provider=sp, workspace_id="ws-1", session_id="s", wake_deps=_wake_deps(ws))

    assert did is True and woken == ["q"], "the person's steer behind the dropped peer message was blocked"
    assert _queued_texts(sp) == [_peer_text("p2")], "one row is realized per checkpoint: what follows it waits"
    [dropped] = _dropped(ws)
    assert dropped["text"] == _peer_text("p1") and "cancelled" in dropped["reason"]


async def test_when_the_wake_refuses_every_queued_peer_row_nothing_is_realized_and_each_drop_is_recorded(monkeypatch):
    from primer.session.enqueue import OnlyAPersonReopens

    sp, ws = _SP(), _FakeWorkspace()
    await _session_with(sp, [(_peer_text("p1"), _peer()), (_peer_text("p2"), _peer())])

    async def _wake(**kw):
        raise OnlyAPersonReopens("cancelled")

    monkeypatch.setattr("primer.session.pending_messages.wake_session", _wake)
    did = await realize_next_pending(storage_provider=sp, workspace_id="ws-1", session_id="s", wake_deps=_wake_deps(ws))

    assert did is False and sp.pending.rows == {}
    assert [d["text"] for d in _dropped(ws)] == [_peer_text("p1"), _peer_text("p2")]


async def test_a_peer_row_behind_a_pause_stays_in_its_place():
    """The drain replays a queued message as a non-human wake, and a pause that landed since holds it. The hold
    stores it
    again only when it is not already queued: when it is, the queue is unchanged."""
    from primer.session.enqueue import SessionWakeDeps

    sp, ws = _SP(), _FakeWorkspace()
    session = await _session_with(sp, [(_peer_text(f"p{i}"), _peer()) for i in range(3)])
    await sp.sessions.update(session.model_copy(update={"status": SessionStatus.PAUSED}))
    before = sorted(sp.pending.rows)

    did = await realize_next_pending(
        storage_provider=sp, workspace_id="ws-1", session_id="s",
        wake_deps=SessionWakeDeps(storage_provider=sp, scheduler=None, claim_engine=None, workspace_registry=_FakeRegistry(ws)),
    )

    assert did is False
    assert sorted(sp.pending.rows) == before
    assert _decode_records(ws) == []
    assert (await sp.sessions.get("s")).status == SessionStatus.PAUSED
