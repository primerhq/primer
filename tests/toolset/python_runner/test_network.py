"""The connections that the code of a tool opens: primer opens them, by the rule for every address its tools go to."""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from primer.common import netguard
from primer.toolset.python_runner import network, runners
from tests.runner._primer import certificates
from tests.toolset.python_runner.test_calls import _Primer, _run, _value

HOST = "127.0.0.1"


@pytest.fixture(autouse=True)
def _nothing_allowed():
    netguard.configure_egress_allow([])
    yield
    netguard.configure_egress_allow([])


async def _serve(tls: ssl.SSLContext | None = None) -> asyncio.Server:
    """An HTTP server of this test's own that answers with the path it is asked for."""
    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        path = (await reader.readline()).split()[1]
        while (await reader.readline()).strip():
            pass
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(path), path))
        await writer.drain()
        writer.close()

    return await asyncio.start_server(answer, HOST, 0, ssl=tls)


def _port(server: asyncio.Server) -> int:
    return server.sockets[0].getsockname()[1]


@pytest.fixture
async def port() -> AsyncIterator[int]:
    async with await _serve() as server:
        yield _port(server)


async def test_code_reaches_an_address_that_an_admin_allowed(port):
    """More than one connection, and calls to primer in between, with a default timeout that the code set."""
    netguard.configure_egress_allow([HOST])
    out = await _run(
        'import socket\n'
        'from urllib.request import urlopen\n'
        'socket.setdefaulttimeout(20)\n'
        'found = []\n'
        'for n in range(3):\n'
        f'    found.append(urlopen("http://{HOST}:{port}/%d" % n).read().decode())\n'
        '    found.append(ctx.tools.call("misc__echo", n=n)["n"])\n'
        'return found',
        _Primer(),
    )
    assert _value(out) == ["/0", 0, "/1", 1, "/2", 2]


async def test_code_speaks_tls_over_it(tmp_path: Path):
    netguard.configure_egress_allow([HOST])
    authority, context = certificates(tmp_path)
    async with await _serve(context) as server:
        out = await _run(
            'import http.client, ssl\n'
            f'trusted = ssl.create_default_context(cadata={authority.read_text()!r})\n'
            f'connection = http.client.HTTPSConnection("{HOST}", {_port(server)}, context=trusted, timeout=20)\n'
            'connection.request("GET", "/private")\n'
            'return connection.getresponse().read().decode()'
        )
    assert _value(out) == "/private"


@pytest.mark.parametrize(("allowed", "how", "kind", "said"), [
    (False, '("{host}", {port})', "PermissionError", "Allowed internal addresses"),
    (True, '("{host}", {closed})', "ConnectionRefusedError", "Connect"),
    (True, '("{host}", 0)', "OSError", "a port from 1 to 65535"),
    (True, '(5, {port})', "OSError", "the name or address of a host"),
    (True, '("{host}", {port}), 5, ("{host}", 0)', "OSError", "cannot choose the address"),
    (True, '("{host}", {port}), float("nan")', "OSError", "a number of seconds"),
], ids=["not-allowed", "nobody-there", "no-port", "no-host", "its-own-address", "no-time"])
async def test_a_connection_that_is_not_made_is_an_os_error(port, allowed, how, kind, said):
    netguard.configure_egress_allow([HOST] if allowed else [])
    with socket.socket() as gone:       # closed again: a port that is bound and does not listen is silent on macOS
        gone.bind((HOST, 0))
        how = how.format(host=HOST, port=port, closed=gone.getsockname()[1])
    out = await _run(
        f'import socket\ntry:\n    socket.create_connection({how})\nexcept OSError as error:\n    return [type(error).__name__, str(error)]'
    )
    found, message = _value(out)
    assert found == kind and said in message


@pytest.mark.skipif(not runners.confines_tools(), reason="this host does not keep a tool's code in")
async def test_an_address_that_is_allowed_is_reached_through_primer_only(port):
    netguard.configure_egress_allow([HOST])
    body = f'import socket\ntry:\n    socket.socket().connect(("{HOST}", {port}))\n    return "connected"\nexcept PermissionError:\n    return "refused"'
    with socket.socket() as control:
        control.connect((HOST, port))
        control.sendall(b"GET / HTTP/1.1\r\n\r\n")
    assert _value(await _run(body)) == "refused"


async def test_connecting_is_the_tools_own_time(monkeypatch):
    async def never(wanted):
        await asyncio.sleep(60)

    monkeypatch.setattr(runners, "connect_for", never)
    out = await _run(f'import socket\nsocket.create_connection(("{HOST}", 80))', seconds=3.0)
    assert not out.ok and out.error["type"] == "TimeoutError"


async def test_code_that_connects_after_the_answer_does_not_spoil_it(port):
    netguard.configure_egress_allow([HOST])
    out = await _run(
        'import socket, threading\n'
        'def late():\n'
        '    threading.main_thread().join()\n'
        f'    socket.create_connection(("{HOST}", {port}))\n'
        'threading.Thread(target=late).start()\n'
        'return 1'
    )
    assert _value(out) == 1


async def test_a_long_reason_fits_into_one_read_of_the_process(monkeypatch):
    async def odd(host, port):
        raise OSError("\U0001f600" * 5000)

    monkeypatch.setattr(netguard, "vet_host", odd)
    answer = await network.connect_for({"connect": ["made-up.example", 80], "timeout": None})
    assert len(answer) < 8192       # what macOS holds for a socket pair


async def test_a_time_no_clock_can_count_is_cut(port):
    netguard.configure_egress_allow([HOST])
    connection = await network.connect_for({"connect": [HOST, port], "timeout": 10**400})
    with connection:
        assert connection.getpeername() == (HOST, port)


@pytest.mark.parametrize("silent", [False, True], ids=["refused", "silent"])
async def test_the_next_address_of_a_host_is_tried(port, monkeypatch, silent):
    async def both(host, port):
        return ["192.0.2.1", HOST]

    loop = asyncio.get_running_loop()
    connect = loop.sock_connect

    async def first_fails(connection, address):
        if address[0] != HOST:
            await asyncio.sleep(60 if silent else 0)
            raise ConnectionRefusedError
        await connect(connection, address)

    monkeypatch.setattr(netguard, "vet_host", both)
    monkeypatch.setattr(loop, "sock_connect", first_fails)
    async with asyncio.timeout(30):
        with await network.connect("made-up.example", port, 1) as connection:
            assert connection.getpeername() == (HOST, port) and connection.getblocking()
