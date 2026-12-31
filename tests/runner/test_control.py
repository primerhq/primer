"""The runner's control connection, driven against a real local WebSocket server."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from aiohttp import WSMsgType
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import AliveMessage, ReportMessage
from primer.model.workspace import MachineKind
from primer.runner import keys
from primer.runner.control import Identity, StopReason, run_control
from primer.runner.policy import KindUnavailable, PolicyRefusal
from primer.runner.settings import RunnerSettings
from primer.workspace.remote.proof import public_key_text, verify_challenge, verify_new_key
from tests.runner._primer import FakePrimer, FakeWorkspaces, Sleeps, certificates, create_params

_MIB = 1024 * 1024


def _identity(kind: type = MLDSA65PrivateKey) -> Identity:
    return Identity(provider_id="remote-1", machine_name="office-pc", private_key=kind.generate())


@asynccontextmanager
async def _running(url: str, workspaces: FakeWorkspaces, *, identity: Identity | None = None, **options):
    """``run_control`` in the background; stopped, and its failure raised, on the way out."""
    stop = asyncio.Event()
    ca_file = options.pop("ca_file", None)
    settings = RunnerSettings(primer_url=url, root=Path("/unused"), ca_file=ca_file)
    options.setdefault("sleep", Sleeps())
    options.setdefault("jitter", lambda: 1.0)
    task = asyncio.create_task(
        run_control(settings, identity or _identity(), workspaces, stop=stop, **options)
    )
    try:
        yield task, stop
    finally:
        stop.set()
        async with asyncio.timeout(5):
            await task


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------
# Saying who it is
# ---------------------------------------------------------------------------


async def test_a_machine_signs_the_challenge_and_says_what_it_can_do() -> None:
    identity, workspaces = _identity(), FakeWorkspaces()
    async with FakePrimer() as primer, _running(primer.url, workspaces, identity=identity):
        link = await primer.joined(nonce="the-nonce")

        hello = link.hello
        assert (hello.provider_id, hello.protocol) == ("remote-1", 1)
        public = public_key_text(identity.private_key)
        assert verify_challenge(public, "remote-1", "the-nonce", hello.signature)
        assert not verify_challenge(public, "remote-1", "another-nonce", hello.signature)
        assert hello.report.kinds == workspaces.machine_kinds
        assert hello.report.sandbox == "sandbox-exec"  # the workspaces' own answer
        assert hello.report.workspace_ids == ["ws-old"]
        assert hello.report.recent_workspace_ids == [], "the fake's workspaces are never recent"
        assert hello.report.runner_version and hello.report.os and hello.report.arch


async def test_the_hello_carries_the_confinement_the_workspaces_answer() -> None:
    """What ``MachineWorkspaces.sandbox()`` answers
    rides out on the hello's report, whatever it answers - a level, ``unavailable``, or ``None`` when the machine
    has no confinement to report. The backend reads exactly this word for a local workspace's sandbox label."""
    for answered in ("bwrap", "unavailable", None):
        workspaces = FakeWorkspaces()
        workspaces.sandbox_level = answered
        async with FakePrimer() as primer, _running(primer.url, workspaces, identity=_identity()):
            link = await primer.joined()
            assert link.hello.report.sandbox == answered


# ---------------------------------------------------------------------------
# Trading an older key
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _with_an_older_key(folder: Path, *, answer: int = 204, **options):
    """A runner that joined with an Ed25519 key, and what primer answers when it asks to trade it."""
    identity, sleeps = _identity(Ed25519PrivateKey), Sleeps()
    keys.save_key(folder, identity.private_key)
    async with FakePrimer() as primer:
        primer.key_answer = answer
        async with _running(
            primer.url, FakeWorkspaces(), identity=identity, sleep=sleeps, key_folder=folder, **options
        ) as (task, _):
            yield primer, public_key_text(identity.private_key), sleeps, task


def _stored(folder: Path) -> str:
    return public_key_text(keys.read_key(folder))


async def test_an_older_key_is_traded_before_the_first_connection(tmp_path: Path) -> None:
    async with _with_an_older_key(tmp_path) as (primer, old, sleeps, task):
        link = await primer.joined(nonce="n-1")
        [asked] = primer.new_keys
        assert verify_new_key(old, "remote-1", asked["public_key"], asked["signature"])
        assert verify_challenge(asked["public_key"], "remote-1", "n-1", link.hello.signature)
        assert _stored(tmp_path) == asked["public_key"]
        assert [path.name for path in tmp_path.iterdir()] == ["key.pem"]

        await link.close(1011)
        await sleeps.wake(1.0)
        link = await primer.joined()
        assert len(primer.new_keys) == 1, "the new key is not traded again"

        await link.close(4401)
        async with asyncio.timeout(5):
            assert await task is StopReason.UNKNOWN_MACHINE, "a refusal of the new key is final at once"


async def test_an_older_primer_leaves_the_key_as_it_is(tmp_path: Path) -> None:
    async with _with_an_older_key(tmp_path, answer=404) as (primer, old, *_):
        link = await primer.joined(nonce="n-1")
        assert verify_challenge(old, "remote-1", "n-1", link.hello.signature)
        assert _stored(tmp_path) == old


async def test_a_trade_with_no_clear_answer_is_asked_again_with_the_same_key(tmp_path: Path) -> None:
    async with _with_an_older_key(tmp_path, answer=503) as (primer, old, sleeps, _):
        await _until(lambda: sleeps.asked)
        assert primer.connections == 0, "primer may have taken the new key, so the old one is not tried"
        assert _stored(tmp_path) == old
        primer.key_answer = 204
        await sleeps.wake(1.0)
        await primer.joined()
        first, second = primer.new_keys
        assert first["public_key"] == second["public_key"] == _stored(tmp_path)


async def test_a_machine_whose_answer_was_lost_is_not_ended_by_its_older_key(tmp_path: Path) -> None:
    """Primer took the new key, and the next to answer is a process that has no such route yet."""
    async with _with_an_older_key(tmp_path, answer=404) as (primer, _, sleeps, task):
        await (await primer.link()).close(4401)
        await _until(lambda: sleeps.asked)
        primer.key_answer = 204
        await sleeps.wake(1.0)
        await primer.joined()
        assert not task.done()


async def test_a_removed_machine_with_an_older_key_gives_up_after_ten_minutes(tmp_path: Path) -> None:
    now = [0.0]
    async with _with_an_older_key(tmp_path, answer=401, clock=lambda: now[0]) as (primer, _, sleeps, task):
        await (await primer.link()).close(4401)
        await _until(lambda: 1.0 in sleeps.asked)
        now[0] = 600.0
        await sleeps.wake(1.0)
        await (await primer.joined()).close(4401)  # the welcome before it starts the count again
        await _until(lambda: 2.0 in sleeps.asked)
        now[0] = 1200.0
        await sleeps.wake(2.0)
        await (await primer.link()).close(4401)
        async with asyncio.timeout(5):
            assert await task is StopReason.UNKNOWN_MACHINE


def test_a_next_key_that_cannot_be_read_is_not_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    left = keys.next_key(tmp_path)

    def busy(*_: object) -> None:
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(keys, "read_key", busy)
        with pytest.raises(PermissionError):
            keys.next_key(tmp_path)
    assert public_key_text(keys.next_key(tmp_path)) == public_key_text(left)


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------


async def test_create_and_destroy_are_done_and_answered() -> None:
    workspaces = FakeWorkspaces()
    async with FakePrimer() as primer, _running(primer.url, workspaces):
        link = await primer.joined()

        made = await link.call("1", "create", create_params("ws-1"))
        assert (made.id, made.ok, made.error) == ("1", True, None)
        assert made.value == {"instance_id": "box-ws-1", "workspace_root": "/workspace"}

        gone = await link.call("2", "destroy", {"workspace_id": "ws-1"})
        assert (gone.id, gone.ok) == ("2", True)
        assert workspaces.events == ["creating ws-1", "created ws-1", "destroyed ws-1"]


@pytest.mark.parametrize(
    ("raised", "code", "message"),
    [
        (NotFoundError("workspace 'ws-1' not found on this machine"), "not_found",
         "workspace 'ws-1' not found on this machine"),
        (PolicyRefusal("container.enabled", "Switched off (container.enabled)"), "refused",
         "Switched off (container.enabled)"),
        (KindUnavailable("Docker is not running on this machine"), "unavailable",
         "Docker is not running on this machine"),
        (ConfigError("the image has no runtime"), "failed", "the image has no runtime"),
        (ValueError("boom /home/someone"), "failed", "ValueError"),
    ],
)
async def test_each_kind_of_error_is_answered_with_its_code(raised: Exception, code: str, message: str) -> None:
    workspaces = FakeWorkspaces()
    workspaces.raises = raised
    async with FakePrimer() as primer, _running(primer.url, workspaces):
        link = await primer.joined()

        answer = await link.call("1", "destroy", {"workspace_id": "ws-1"})

        assert (answer.ok, answer.error.code, answer.error.message) == (False, code, message)


async def test_a_long_error_text_is_cut_to_what_primer_accepts() -> None:
    workspaces = FakeWorkspaces()
    workspaces.raises = ConfigError("x" * 5000)
    async with FakePrimer() as primer, _running(primer.url, workspaces):
        link = await primer.joined()

        answer = await link.call("1", "destroy", {"workspace_id": "ws-1"})

        assert answer.error.message == "x" * 2000


async def test_a_call_that_cannot_be_read_is_answered_and_the_link_stays() -> None:
    workspaces = FakeWorkspaces()
    async with FakePrimer() as primer, _running(primer.url, workspaces):
        link = await primer.joined()
        unreadable = [
            {"type": "call", "id": "a", "method": "reboot", "params": {}},
            {"type": "call", "id": "b", "method": "create", "params": {"workspace_id": 5}},
            {"type": "call", "id": "c", "method": "destroy", "params": {}, "extra": "field"},
        ]
        for message in unreadable:
            await link.ws.send_str(json.dumps(message))
            answer = await link.read()
            assert (answer.id, answer.ok, answer.error.code) == (message["id"], False, "failed")
            assert answer.error.message == "primer-runner cannot read this call"

        # Nothing to answer: no id primer would accept, or not a call at all.
        await link.ws.send_str("not json")
        await link.ws.send_str(json.dumps(["a", "list"]))
        await link.ws.send_str(json.dumps({"type": "something-new"}))
        await link.ws.send_str(json.dumps({"type": "call", "method": "reboot"}))
        await link.ws.send_str(json.dumps({"type": "call", "id": "x" * 65, "method": "reboot", "params": {}}))
        await link.ws.send_bytes(b"\x00\x01")

        assert (await link.call("2", "destroy", {"workspace_id": "ws-1"})).ok
        assert workspaces.events == ["destroyed ws-1"]
        assert primer.connections == 1


async def test_a_frame_over_one_mebibyte_is_refused_with_4400() -> None:
    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces()):
        link = await primer.joined()

        await link.ws.send_str(json.dumps({"type": "call", "id": "big", "method": "x" * _MIB}))

        closing = await link.frame()
        assert (closing.type, closing.data) == (WSMsgType.CLOSE, 4400)


async def test_something_else_than_a_challenge_is_refused_and_tried_again() -> None:
    sleeps = Sleeps()
    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces(), sleep=sleeps):
        link = await primer.link()
        await link.ws.send_str(json.dumps({"type": "welcome", "connection_id": "c", "primer_version": "1"}))

        closing = await link.frame()
        assert (closing.type, closing.data) == (WSMsgType.CLOSE, 4400)
        await sleeps.wake(1.0)
        await primer.joined()


async def test_a_slow_create_holds_up_neither_alive_nor_another_call() -> None:
    workspaces, sleeps = FakeWorkspaces(), Sleeps()
    async with FakePrimer() as primer, _running(primer.url, workspaces, sleep=sleeps):
        link = await primer.joined()
        await link.send_call("1", "create", create_params("slow-1"))
        await _until(lambda: "creating slow-1" in workspaces.events)

        await sleeps.wake(10.0)
        assert isinstance(await link.read(), AliveMessage)
        assert (await link.call("2", "create", create_params("ws-2"))).id == "2"

        workspaces.release.set()
        answer = await link.read()
        assert (answer.id, answer.ok) == ("1", True)


async def test_alive_goes_out_every_10_seconds_and_a_report_only_when_something_changed() -> None:
    workspaces, sleeps = FakeWorkspaces(), Sleeps()
    async with FakePrimer() as primer, _running(primer.url, workspaces, sleep=sleeps):
        link = await primer.joined()
        for _ in range(2):
            await sleeps.wake(10.0)
            assert isinstance(await link.read(), AliveMessage)

        await sleeps.wake(60.0)  # nothing changed: nothing to say
        await sleeps.wake(10.0)
        assert isinstance(await link.read(), AliveMessage)

        workspaces.machine_kinds = [MachineKind(kind="container", available=False, reason="Docker is off")]
        await sleeps.wake(60.0)
        report = await link.read()
        assert isinstance(report, ReportMessage)
        assert report.report.kinds == workspaces.machine_kinds

        workspaces.workspace_ids = ["ws-old", "ws-new"]
        await sleeps.wake(60.0)
        assert (await link.read()).report.workspace_ids == ["ws-old", "ws-new"]


async def test_a_create_outlives_the_link_that_asked_for_it() -> None:
    workspaces, sleeps = FakeWorkspaces(), Sleeps()
    async with FakePrimer() as primer, _running(primer.url, workspaces, sleep=sleeps):
        link = await primer.joined()
        await link.send_call("1", "create", create_params("slow-1"))
        await _until(lambda: "creating slow-1" in workspaces.events)
        await link.close(1012)
        await sleeps.wake(1.0)
        again = await primer.joined()

        workspaces.release.set()

        await _until(lambda: "created slow-1" in workspaces.events)
        assert (await again.call("2", "destroy", {"workspace_id": "slow-1"})).ok


# ---------------------------------------------------------------------------
# Streams
# ---------------------------------------------------------------------------


def _stream(env: dict[str, str] | None = None) -> dict:
    return {"workspace_id": "ws-1", "stream_id": "s-1", "ticket": "ticket-made-up", "env": env or {}}


async def test_a_stream_call_is_answered_once_the_stream_is_up() -> None:
    workspaces, carried, up, over = FakeWorkspaces(), [], asyncio.Event(), asyncio.Event()

    async def carry(given, params, *, streams_url, session, opened) -> None:
        carried.append((given, params.workspace_id, params.stream_id, params.ticket, streams_url))
        await up.wait()
        opened()
        await over.wait()

    async with FakePrimer() as primer, _running(primer.url, workspaces, carry=carry):
        link = await primer.joined()
        await link.send_call("1", "open_stream", _stream())
        await _until(lambda: carried)
        assert (await link.call("2", "destroy", {"workspace_id": "other"})).id == "2"  # "1" is still waiting

        up.set()

        answer = await link.read()
        assert (answer.id, answer.ok) == ("1", True)
        expected_url = primer.url.replace("http://", "ws://") + "/v1/runners/streams"
        assert carried == [(workspaces, "ws-1", "s-1", "ticket-made-up", expected_url)]
        over.set()


@pytest.mark.parametrize(
    ("raised", "code", "message"),
    [
        (NotFoundError("workspace 'ws-1' not found on this machine"), "not_found",
         "workspace 'ws-1' not found on this machine"),
        (OSError("connection refused"), "failed", "OSError"),
    ],
)
async def test_a_stream_that_cannot_open_says_why(raised: Exception, code: str, message: str) -> None:
    async def carry(given, params, *, streams_url, session, opened) -> None:
        raise raised

    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces(), carry=carry):
        link = await primer.joined()

        answer = await link.call("1", "open_stream", _stream())

        assert (answer.ok, answer.error.code, answer.error.message) == (False, code, message)


async def test_a_stream_that_ends_without_ever_being_up_is_not_reported_up() -> None:
    async def carry(given, params, *, streams_url, session, opened) -> None:
        return

    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces(), carry=carry):
        link = await primer.joined()

        answer = await link.call("1", "open_stream", _stream())

        assert (answer.ok, answer.error.code) == (False, "failed")
        assert answer.error.message == "the stream ended before it was up"


# ---------------------------------------------------------------------------
# Ending and coming back
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (4401, StopReason.UNKNOWN_MACHINE),
        (4409, StopReason.SUPERSEDED),
        (4410, StopReason.KEY_REMOVED),
        (4426, StopReason.PROTOCOL_MISMATCH),
    ],
)
@pytest.mark.parametrize("welcomed", [False, True])
async def test_a_close_that_is_for_good_ends_the_run(code: int, reason: StopReason, welcomed: bool) -> None:
    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces()) as (task, _):
        link = await (primer.joined() if welcomed else primer.link())
        await link.close(code)

        async with asyncio.timeout(5):
            assert await task is reason
        assert primer.connections == 1
        assert reason.advice


async def test_a_dropped_link_comes_back_after_growing_pauses() -> None:
    sleeps = Sleeps()
    pauses = [1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 15.0]
    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces(), sleep=sleeps) as (task, _):
        for pause in pauses:
            link = await primer.link()
            await link.close(1011)
            await sleeps.wake(pause)
        assert sleeps.asked == pauses
        assert not task.done()


async def _joined_and_beating(primer: FakePrimer, sleeps: Sleeps):
    """A connection the runner itself knows is up: its first alive has arrived."""
    link = await primer.joined()
    await sleeps.wake(10.0)
    assert isinstance(await link.read(), AliveMessage)
    return link


async def test_a_link_that_lasted_a_minute_starts_the_pauses_again() -> None:
    sleeps, now = Sleeps(), [1000.0]
    async with FakePrimer() as primer, _running(
        primer.url, FakeWorkspaces(), sleep=sleeps, clock=lambda: now[0]
    ):
        for pause in (1.0, 2.0):
            await (await primer.link()).close(1011)
            await sleeps.wake(pause)

        short = await _joined_and_beating(primer, sleeps)
        now[0] += 59.0
        await short.close(1011)
        await sleeps.wake(4.0)

        long = await _joined_and_beating(primer, sleeps)
        now[0] += 60.0
        await long.close(1011)
        await sleeps.wake(1.0)
        await primer.joined()


async def test_the_pauses_are_spread_by_half_either_way() -> None:
    sleeps = Sleeps()
    seen: list[float] = []
    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces(), sleep=sleeps, jitter=None):
        for base in (1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 15.0):
            await (await primer.link()).close(1011)
            await _until(lambda: len(sleeps.asked) > len(seen))
            pause = sleeps.asked[-1]
            assert base * 0.5 <= pause <= base * 1.5
            seen.append(pause / base)
            await sleeps.wake(pause)
    assert len(set(seen)) > 1


async def test_nothing_listening_is_tried_again_rather_than_ending() -> None:
    async with FakePrimer() as primer:
        url = primer.url
    sleeps = Sleeps()
    async with _running(url, FakeWorkspaces(), sleep=sleeps) as (task, _):
        await sleeps.wake(1.0)
        await sleeps.wake(2.0)
        assert not task.done()


async def test_stop_closes_a_live_link_cleanly() -> None:
    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces()) as (task, stop):
        link = await primer.joined()

        stop.set()

        closing = await link.frame()
        assert (closing.type, closing.data) == (WSMsgType.CLOSE, 1000)
        async with asyncio.timeout(5):
            assert await task is StopReason.STOPPED


async def test_stop_ends_a_pause() -> None:
    sleeps = Sleeps()
    async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces(), sleep=sleeps) as (task, stop):
        await (await primer.link()).close(1011)
        await _until(lambda: sleeps.asked == [1.0])

        stop.set()

        async with asyncio.timeout(5):
            assert await task is StopReason.STOPPED


# ---------------------------------------------------------------------------
# The way there: proxy and private certificate authority
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _proxy():
    """Records the first line of every request it gets, and hangs up."""
    seen: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append((await reader.readline()).decode().strip())
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", seen
    finally:
        server.close()
        await server.wait_closed()


def _proxy_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


async def test_the_https_proxy_of_the_environment_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _proxy() as (proxy, seen):
        _proxy_env(monkeypatch, HTTPS_PROXY=proxy)
        async with _running("https://primer.invalid", FakeWorkspaces()):
            await _until(lambda: seen)
    assert seen[0] == "CONNECT primer.invalid:443 HTTP/1.1"


async def test_no_proxy_and_loopback_addresses_go_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _proxy() as (proxy, seen):
        _proxy_env(monkeypatch, HTTPS_PROXY=proxy, HTTP_PROXY=proxy, NO_PROXY="primer.invalid")
        sleeps = Sleeps()
        async with _running("https://primer.invalid", FakeWorkspaces(), sleep=sleeps):
            await _until(lambda: sleeps.asked)
        async with FakePrimer() as primer, _running(primer.url, FakeWorkspaces()):
            await primer.joined()
    assert seen == []


async def test_ca_file_adds_a_private_certificate_authority(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    ca_file, server_context = certificates(tmp_path)
    async with FakePrimer(ssl_context=server_context) as primer:
        sleeps = Sleeps()
        with caplog.at_level(logging.WARNING, "primer.runner"):
            async with _running(primer.url, FakeWorkspaces(), sleep=sleeps):
                await _until(lambda: sleeps.asked)  # without the authority the certificate is refused
        assert primer.connections == 0

        async with _running(primer.url, FakeWorkspaces(), ca_file=ca_file):
            await primer.joined()
