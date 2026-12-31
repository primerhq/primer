"""Workspace streams and the internal routes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tracemalloc

import aiohttp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.requests import HTTPConnection

from primer.common.log import _NO_FRAME_DUMPS
from primer.common.tls import trusting
from primer.model.runner import CallMessage, OpenStreamParams, RunnerMachine
from primer.workspace.remote.hub import MachineCallError, MachineHub
from primer.workspace.remote.proof import (
    StreamTicket,
    mint_internal_ticket,
    mint_stream_ticket,
    public_key_text,
    read_stream_ticket,
)

from tests.api._machines import Runner, database, eventually, machine, primer
from tests.runner._primer import certificates

SECRET_VALUE = "made-up-env-value-5f2a91"


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as http:
        yield http


@pytest.fixture
async def key(storage):
    return await machine(storage)


def _bearer(ticket: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {ticket}"}


async def _dial_stream(session, url: str, ticket: str, **kwargs) -> aiohttp.ClientWebSocketResponse:
    """What a runner does with the ticket of an ``open_stream`` call."""
    return await session.ws_connect(f"{url}/v1/runners/streams", headers=_bearer(ticket), **kwargs)


async def _refused(connecting) -> int:
    with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
        await connecting
    return refused.value.status


def _params(call: CallMessage) -> OpenStreamParams:
    assert call.method == "open_stream"
    return OpenStreamParams.model_validate(call.params)


async def _text(ws) -> str:
    async with asyncio.timeout(5):
        frame = await ws.receive()
    assert frame.type == aiohttp.WSMsgType.TEXT, frame
    return frame.data


async def _data(ws) -> bytes:
    async with asyncio.timeout(5):
        frame = await ws.receive()
    assert frame.type == aiohttp.WSMsgType.BINARY, frame
    return frame.data


async def _close_code(ws) -> int:
    async with asyncio.timeout(5):
        while True:
            frame = await ws.receive()
            if frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                return ws.close_code


async def test_a_stream_that_arrives_before_the_result_is_taken(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        opening = asyncio.create_task(api.hub.open_stream("remote-1", "ws-1", {"A": "1"}))
        call = await runner.call()
        params = _params(call)
        assert (params.workspace_id, params.env) == ("ws-1", {"A": "1"})
        theirs = await _dial_stream(session, api.url, params.ticket)
        await runner.answer(call)
        ours = await opening
        await ours.send_text("to the machine")
        await theirs.send_str("from the machine")
        assert await _text(theirs) == "to the machine"
        assert await ours.receive_text() == "from the machine"
        api.hub.release(ours)


async def test_a_result_that_arrives_before_the_stream_is_taken(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        opening = asyncio.create_task(api.hub.open_stream("remote-1", "ws-1", {}))
        call = await runner.call()
        await runner.answer(call)
        await asyncio.sleep(0.1)
        assert not opening.done()
        theirs = await _dial_stream(session, api.url, _params(call).ticket)
        ours = await opening
        await theirs.send_str("late")
        assert await ours.receive_text() == "late"
        api.hub.release(ours)


async def test_a_call_that_fails_closes_the_stream_it_already_got(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        opening = asyncio.create_task(api.hub.open_stream("remote-1", "ws-1", {}))
        call = await runner.call()
        theirs = await _dial_stream(session, api.url, _params(call).ticket)
        await runner.refuse(call, "failed")
        with pytest.raises(MachineCallError):
            await opening
        assert await _close_code(theirs) == 1011


async def test_a_cancelled_open_closes_the_stream_it_already_got(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        opening = asyncio.create_task(api.hub.open_stream("remote-1", "ws-1", {}))
        call = await runner.call()
        theirs = await _dial_stream(session, api.url, _params(call).ticket)
        await asyncio.sleep(0.1)
        opening.cancel()
        assert await _close_code(theirs) == 1011


async def test_a_stream_nobody_brings_in_time_fails_and_is_then_refused(storage, session, key) -> None:
    async with primer(storage, stream_seconds=0.2) as api:
        runner = await Runner.connect(session, api.url, key)
        opening = asyncio.create_task(api.hub.open_stream("remote-1", "ws-1", {}))
        call = await runner.call()
        await runner.answer(call)
        with pytest.raises(MachineCallError) as late:
            await opening
        assert late.value.code == "unreachable"
        assert await _refused(_dial_stream(session, api.url, _params(call).ticket)) == 401


async def test_a_stream_ticket_works_once(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        opening = asyncio.create_task(api.hub.open_stream("remote-1", "ws-1", {}))
        call = await runner.call()
        ticket = _params(call).ticket
        await _dial_stream(session, api.url, ticket)
        assert await _refused(_dial_stream(session, api.url, ticket)) == 401
        await runner.answer(call)
        ours = await opening
        assert await _refused(_dial_stream(session, api.url, ticket)) == 401
        api.hub.release(ours)


async def test_a_stream_without_a_good_ticket_is_refused_before_it_is_accepted(storage, session, key) -> None:
    async with primer(storage) as api:
        unknown = mint_stream_ticket(api.hub.secret, StreamTicket("remote-1", "ws-1", "made-up", api.url))
        other = mint_stream_ticket("another-made-up-secret", StreamTicket("remote-1", "ws-1", "made-up", api.url))
        internal = mint_internal_ticket(api.hub.secret, "remote-1", "ws-1", "stream")
        assert await _refused(session.ws_connect(f"{api.url}/v1/runners/streams")) == 401
        for ticket in (unknown, other, internal, "made-up"):
            assert await _refused(_dial_stream(session, api.url, ticket)) == 401


@pytest.mark.parametrize("https", [False, True], ids=["http", "https"])
async def test_another_process_passes_the_stream_to_the_owner(storage, key, tmp_path, monkeypatch, https) -> None:
    ca_file, _ = certificates(tmp_path)
    leaf, tls = (tmp_path / "leaf.pem", trusting(ca_file)) if https else (None, None)
    async with (
        aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls or True)) as session,
        primer(storage, certificate=leaf) as owner,
        primer(storage, certificate=leaf, tls=tls) as other,
    ):
        noted = []
        for api in (owner, other):
            monkeypatch.setattr(api.hub, "note_peer", lambda _, api=api: noted.append(api))
        runner = await Runner.connect(session, owner.url, key)
        opening = asyncio.create_task(owner.hub.open_stream("remote-1", "ws-1", {}))
        call = await runner.call()
        ticket = _params(call).ticket
        assert read_stream_ticket(owner.hub.secret, ticket).owner_url == owner.url
        theirs = await _dial_stream(session, other.url, ticket)  # a load balancer's choice
        await runner.answer(call)
        ours = await opening
        await theirs.send_bytes(b"\x00from the machine")
        assert await ours.receive_bytes() == b"\x00from the machine"
        await ours.send_bytes(b"\x01to the machine")
        assert await _data(theirs) == b"\x01to the machine"
        await theirs.close(code=4001)
        with pytest.raises(Exception) as closed:  # WebSocketDisconnect, with the code
            await ours.receive_bytes()
        assert closed.value.code == 4001
        owner.hub.release(ours)
        assert noted == [owner], "a machine's own stream is no peer"


@pytest.mark.parametrize(
    ("client", "scheme", "before", "after"),
    [
        ("10.0.0.1", "http", None, None),
        ("10.0.0.2", "http", None, False),
        ("10.0.0.2", "https", None, True),
        ("10.0.0.2", "ws", True, False),
        ("10.0.0.2", "wss", False, False),
    ],
    ids=["this machine", "plain", "https", "one plain after https", "https after one plain"],
)
async def test_how_another_machine_reached_this_process_is_noted(
    storage, caplog: pytest.LogCaptureFixture, client, scheme, before, after
) -> None:
    hub = MachineHub(storage, owner_url=lambda: "http://10.0.0.1:8000", secret="made-up")
    hub.peers_encrypted = before
    connection = HTTPConnection(
        {
            "type": "http" if scheme.startswith("http") else "websocket", "scheme": scheme, "path": "/",
            "query_string": b"", "headers": [], "client": (client, 50000), "server": ("10.0.0.1", 8000),
        }
    )
    for _ in range(2):
        hub.note_peer(connection)
    assert hub.peers_encrypted is after
    warned = [r for r in caplog.records if "PRIMER_TLS_CERT_FILE" in r.getMessage()]
    assert len(warned) == (1 if after is False and before is not False else 0)


async def test_a_forwarded_stream_is_not_forwarded_again(storage, session, key) -> None:
    async with primer(storage) as owner, primer(storage) as other:
        # Unknown to the owner it names, and that is the process that is asked: no loop, and no upstream.
        ticket = mint_stream_ticket(owner.hub.secret, StreamTicket("remote-1", "ws-1", "made-up", owner.url))
        assert await _refused(_dial_stream(session, other.url, ticket)) == 401
        assert await _refused(_dial_stream(session, owner.url, ticket)) == 401


async def _internal_call(session, api, ticket: str, params: dict, method: str = "destroy"):
    async with session.post(
        f"{api.url}/v1/internal/runners/remote-1/calls",
        headers=_bearer(ticket),
        json={"method": method, "params": params, "timeout": 5},
    ) as answer:
        return answer.status, await answer.json()


async def test_the_call_route_answers_what_the_machine_said(storage, session, key) -> None:
    async with primer(storage) as api:
        def ticket() -> str:
            return mint_internal_ticket(api.hub.secret, "remote-1", "ws-1", "destroy")

        status, _ = await _internal_call(session, api, ticket(), {"workspace_id": "ws-1"})
        assert status == 503, "the machine is not connected"

        runner = await Runner.connect(session, api.url, key)
        asking = asyncio.create_task(_internal_call(session, api, ticket(), {"workspace_id": "ws-1"}))
        await runner.refuse(await runner.call(), "not_found", "no such workspace")
        assert await asking == (200, {"ok": False, "error": {"code": "not_found", "message": "no such workspace"}})


@pytest.mark.parametrize("wrong", ["none", "action", "workspace", "provider", "secret", "used", "stream ticket"])
async def test_the_call_route_takes_only_its_own_ticket_once(storage, session, key, wrong) -> None:
    async with primer(storage) as api:
        secret = api.hub.secret
        ticket = {
            "none": "",
            "action": mint_internal_ticket(secret, "remote-1", "ws-1", "create"),
            "workspace": mint_internal_ticket(secret, "remote-1", "ws-2", "destroy"),
            "provider": mint_internal_ticket(secret, "remote-2", "ws-1", "destroy"),
            "secret": mint_internal_ticket("another-made-up-secret", "remote-1", "ws-1", "destroy"),
            "used": mint_internal_ticket(secret, "remote-1", "ws-1", "destroy"),
            "stream ticket": mint_stream_ticket(secret, StreamTicket("remote-1", "ws-1", "s", api.url)),
        }[wrong]
        if wrong == "used":
            assert (await _internal_call(session, api, ticket, {"workspace_id": "ws-1"}))[0] == 503
        assert (await _internal_call(session, api, ticket, {"workspace_id": "ws-1"}))[0] == 401


async def test_the_call_route_does_not_open_streams(storage, session, key) -> None:
    async with primer(storage) as api:
        ticket = mint_internal_ticket(api.hub.secret, "remote-1", "ws-1", "open_stream")
        status, _ = await _internal_call(session, api, ticket, {"workspace_id": "ws-1"}, method="open_stream")
        assert status == 422


def _stream_url(api, workspace_id: str = "ws-1") -> str:
    return f"{api.url}/v1/internal/runners/remote-1/workspaces/{workspace_id}/stream"


async def _caller(session, api, env: dict[str, str] | None = None) -> aiohttp.ClientWebSocketResponse:
    """What the worker's side does: connect with an internal ticket, then say what the workspace's env is."""
    ticket = mint_internal_ticket(api.hub.secret, "remote-1", "ws-1", "stream")
    ws = await session.ws_connect(_stream_url(api), headers=_bearer(ticket), max_msg_size=4 * 1024 * 1024)
    await ws.send_json({"env": env or {}})
    return ws


async def _joined(session, api, runner, env=None):
    """Both ends of one workspace stream, through primer: (the caller's, the runner's)."""
    caller = await _caller(session, api, env)
    call = await runner.call()
    machine_side = await _dial_stream(session, api.url, _params(call).ticket, max_msg_size=4 * 1024 * 1024)
    await runner.answer(call)
    assert await _text(caller) == '{"ok":true}'
    return caller, machine_side


async def test_a_workspace_stream_passes_frames_as_they_are(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        caller = await _caller(session, api, {"SECRET": SECRET_VALUE})
        call = await runner.call()
        assert _params(call).env == {"SECRET": SECRET_VALUE}
        theirs = await _dial_stream(session, api.url, _params(call).ticket)
        await runner.answer(call)
        assert await _text(caller) == '{"ok":true}'
        await caller.send_str("hello")
        await caller.send_bytes(b"\x01piece")
        await theirs.send_str("world")
        assert (await _text(theirs), await _data(theirs)) == ("hello", b"\x01piece")
        assert await _text(caller) == "world"


@pytest.mark.parametrize("closing", ["caller", "machine"])
async def test_when_one_side_closes_the_other_closes_with_the_same_code(storage, session, key, closing) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        caller, theirs = await _joined(session, api, runner)
        first, other = (caller, theirs) if closing == "caller" else (theirs, caller)
        closing_first = asyncio.create_task(first.close(code=4007))
        assert await _close_code(other) == 4007
        await closing_first


@pytest.mark.parametrize(("dropped_with", "stream_goes_on"), [(4410, False), (4409, True)])
async def test_a_removed_key_closes_the_streams_too(storage, session, key, dropped_with, stream_goes_on) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        caller, theirs = await _joined(session, api, runner)
        await api.hub.drop("remote-1", dropped_with)
        assert await runner.closed() == dropped_with
        if stream_goes_on:  # a stream is a connection of its own: only a removed key ends it
            await caller.send_str("still here")
            assert await _text(theirs) == "still here"
        else:
            assert await _close_code(theirs) == 4410
            assert await _close_code(caller) == 4410


async def _still_passes(caller, theirs) -> None:
    await caller.send_str("still here")
    assert await _text(theirs) == "still here"


async def _drops_its_connection(api, runner) -> None:
    await runner.ws.close()

    async def gone() -> bool:
        return not api.hub.connected("remote-1")

    await eventually(gone)


async def _change_key(storage, key, to: str | None) -> None:
    await storage.get_storage(RunnerMachine).patch_if(
        "remote-1", {"public_key": to}, where={"public_key": [public_key_text(key)]}
    )


async def test_removing_the_key_after_a_reconnect_closes_the_older_streams(storage, session, key) -> None:
    async with primer(storage) as api:  # the 15 s timers play no part here
        first = await Runner.connect(session, api.url, key)
        caller, theirs = await _joined(session, api, first)
        again = await Runner.connect(session, api.url, key)
        await _still_passes(caller, theirs)
        await api.hub.drop("remote-1", 4410)
        assert await again.closed() == 4410
        assert await _close_code(theirs) == 4410
        assert await _close_code(caller) == 4410


async def test_removing_the_key_while_the_machine_is_away_closes_its_streams(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        caller, theirs = await _joined(session, api, runner)
        await _drops_its_connection(api, runner)
        await _still_passes(caller, theirs)
        await api.hub.drop("remote-1", 4410)
        assert await _close_code(theirs) == 4410
        assert await _close_code(caller) == 4410


@pytest.mark.parametrize("gone", ["key removed", "another key joined", "row deleted"])
async def test_a_stream_without_its_connection_is_closed_once_its_key_is_gone(storage, session, key, gone) -> None:
    async with primer(storage, heartbeat_seconds=0.05) as api:  # nobody calls drop: the process has to look
        runner = await Runner.connect(session, api.url, key)
        caller, theirs = await _joined(session, api, runner)
        await _drops_its_connection(api, runner)
        await asyncio.sleep(0.3)
        await _still_passes(caller, theirs)  # a lost link removes nothing
        if gone == "row deleted":
            await storage.get_storage(RunnerMachine).delete("remote-1")
        else:
            other = public_key_text(Ed25519PrivateKey.generate()) if gone == "another key joined" else None
            await _change_key(storage, key, other)
        assert await _close_code(theirs) == 4410
        assert await _close_code(caller) == 4410


async def test_a_key_removed_after_the_machine_moved_to_another_process_closes_the_streams_here(
    storage, session, key
) -> None:
    async with primer(storage, heartbeat_seconds=0.05) as here, primer(storage, heartbeat_seconds=0.05) as there:
        runner = await Runner.connect(session, here.url, key)
        caller, theirs = await _joined(session, here, runner)
        moved = await Runner.connect(session, there.url, key)
        assert await runner.closed() == 4409
        await asyncio.sleep(0.3)
        await _still_passes(caller, theirs)  # a plain reconnect keeps its streams
        await _change_key(storage, key, None)
        assert await moved.closed() == 4410
        assert await _close_code(theirs) == 4410
        assert await _close_code(caller) == 4410


async def test_removing_the_key_stops_a_stream_whose_machine_end_reads_nothing(storage, session, key, caplog) -> None:
    """A close cannot be sent past what that end never reads; the stream has to stop passing all the same."""
    async with primer(storage) as api:
        caplog.set_level(logging.WARNING, logger="uvicorn.error")  # as above: do not keep every frame
        runner = await Runner.connect(session, api.url, key)
        caller, theirs = await _joined(session, api, runner)

        async def flood() -> None:
            for _ in range(64):
                await caller.send_bytes(b"\x00" * (1024 * 1024))

        flooding = asyncio.create_task(flood())
        await asyncio.sleep(1)
        assert not flooding.done(), "the machine's end was not blocked"
        dropping = asyncio.create_task(api.hub.drop("remote-1", 4410))
        await asyncio.sleep(0.2)
        await theirs.send_str("sent after the key was removed")
        async with asyncio.timeout(10):
            while (frame := await caller.receive()).type == aiohttp.WSMsgType.TEXT:
                assert frame.data != "sent after the key was removed"
        assert caller.close_code == 4410
        await dropping
        flooding.cancel()
        await asyncio.gather(flooding, return_exceptions=True)
        for end in (caller, theirs):
            end._response.close()  # noqa: SLF001


async def test_a_stream_still_on_its_way_when_the_key_is_removed_is_not_taken(storage, session, key) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        opening = asyncio.create_task(api.hub.open_stream("remote-1", "ws-1", {}))
        call = await runner.call()
        await runner.answer(call)
        await asyncio.sleep(0.1)
        await api.hub.drop("remote-1", 4410)
        with pytest.raises(MachineCallError):
            async with asyncio.timeout(5):  # at once, not after the 30 s a stream may take
                await opening
        assert await _refused(_dial_stream(session, api.url, _params(call).ticket)) == 401


@pytest.mark.parametrize(
    ("code", "closes"), [("not_found", 4404), ("failed", 4503), ("unavailable", 4424), ("refused", 4424)]
)
async def test_a_stream_the_machine_will_not_open(storage, session, key, code, closes) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        caller = await _caller(session, api)
        await runner.refuse(await runner.call(), code)
        assert await _close_code(caller) == closes


async def test_the_stream_route_refuses_at_the_handshake_what_it_can(storage, session, key) -> None:
    async with primer(storage) as api:
        good = mint_internal_ticket(api.hub.secret, "remote-1", "ws-1", "stream")
        wrong = mint_internal_ticket(api.hub.secret, "remote-1", "ws-2", "stream")
        assert await _refused(session.ws_connect(_stream_url(api), headers=_bearer(wrong))) == 401
        assert await _refused(session.ws_connect(_stream_url(api))) == 401
        assert await _refused(session.ws_connect(_stream_url(api), headers=_bearer(good))) == 503


@pytest.mark.parametrize(
    "first",
    ["not json", '{"env": {"A": 1}}', '{"env": {}, "more": 1}', '{"env": {}}' + " " * (1024 * 1024)],
    ids=["not json", "not text values", "another field", "over 1 MiB"],
)
async def test_the_stream_route_needs_the_env_first(storage, session, key, first) -> None:
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        ticket = mint_internal_ticket(api.hub.secret, "remote-1", "ws-1", "stream")
        caller = await session.ws_connect(_stream_url(api), headers=_bearer(ticket))
        await caller.send_str(first)
        assert await _close_code(caller) == 4400
        assert not runner.ws.closed


async def test_a_reader_that_stops_stops_the_sender(storage, session, key, caplog) -> None:
    """What is between the two ends holds a message or so, not what the sender has."""
    async with primer(storage) as api:
        # pytest keeps each debug record, and a frame's record holds the frame: that is not the relay's memory.
        caplog.set_level(logging.WARNING, logger="uvicorn.error")
        runner = await Runner.connect(session, api.url, key)
        caller, theirs = await _joined(session, api, runner)
        piece = b"\x00" * (1024 * 1024)
        sent = 0

        async def send() -> None:
            nonlocal sent
            while sent < 200:
                await theirs.send_bytes(piece)
                sent += 1

        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            sending = asyncio.create_task(send())  # the caller never reads
            await asyncio.sleep(2)
            held = tracemalloc.get_traced_memory()[1] - before
        finally:
            tracemalloc.stop()
        stopped = not sending.done()
        sending.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sending
        # Dropped, not closed: a close waits behind what was never read.
        for end in (caller, theirs):
            end._response.close()  # noqa: SLF001
        assert stopped, "the sender was never stopped"
        assert held < 8 * 1024 * 1024, f"{held} bytes held, {sent} MiB taken from the sender"


async def test_no_ticket_and_no_env_value_reaches_a_log(storage, session, key, caplog, monkeypatch) -> None:
    caplog.set_level(logging.DEBUG)
    # What ``configure_logging`` does for a server: the websockets library's frame dumps go through this logger.
    server_log = logging.getLogger("uvicorn.error")
    monkeypatch.setattr(server_log, "filters", [*server_log.filters, _NO_FRAME_DUMPS])
    tickets = []
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        caller = await _caller(session, api, {"SECRET": SECRET_VALUE})
        call = await runner.call()
        tickets.append(_params(call).ticket)
        theirs = await _dial_stream(session, api.url, tickets[0])
        await runner.refuse(call, "failed", "nothing to see")
        await _close_code(caller)
        await _close_code(theirs)
        await _refused(_dial_stream(session, api.url, tickets[0]))
        await _refused(session.ws_connect(_stream_url(api), headers=_bearer("made-up-internal-ticket")))
        # A frame that primer cannot read, holding a secret.
        await runner.ws.send_str('{"type": "call", "id": "x", "params": {"env": {"S": "' + SECRET_VALUE + '"}}}')
        await runner.closed()
    logged = "\n".join(record.getMessage() for record in caplog.records) + caplog.text
    assert "/v1/runners/streams" in logged, "the access log was not captured"
    for secret in (SECRET_VALUE, *tickets, "made-up-internal-ticket"):
        assert secret not in logged
