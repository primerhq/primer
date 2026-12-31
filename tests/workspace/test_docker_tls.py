"""A remote Docker with certificate fields is reached over TLS.

No Docker daemon: ``aiodocker.Docker`` is a recorder, or it talks to a TLS listener this module runs on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from primer.model.common import stored_row_context
from primer.model.except_ import ConfigError
from primer.model.workspace import ContainerConnectionRemote, ContainerReachabilityHostPort, ContainerWorkspaceConfig
from primer.workspace.runtime.docker import DockerRuntimeAdapter
from tests.runner._primer import certificates

aiodocker = pytest.importorskip("aiodocker")

_KEY_BEGINS = "-----BEGIN PRIVATE KEY-----"


class _Pki:
    """A CA of the test's own, a server context it signed, and the PEM of that CA and of one certificate and key."""

    def __init__(self, folder: Path) -> None:
        folder.mkdir()
        ca_path, self.server = certificates(folder)
        self.ca = ca_path.read_text()
        cert, begins, key = (folder / "leaf.pem").read_text().partition(_KEY_BEGINS)
        self.cert, self.key = cert, begins + key


@pytest.fixture
def pki(tmp_path) -> _Pki:
    return _Pki(tmp_path / "pki")


@pytest.fixture
def made(monkeypatch) -> list:
    """Every ``aiodocker.Docker`` the adapter makes, as a recorder; ``made[0].answer`` is what ``version`` does."""
    clients: list = []

    class _Recorder:
        answer: BaseException | None = None

        def __init__(self, url=None, ssl_context=None) -> None:
            self.url, self.context, self.asked, self.closed = url, ssl_context, 0, 0
            clients.append(self)

        async def version(self):
            self.asked += 1
            if _Recorder.answer is not None:
                raise _Recorder.answer
            return {}

        async def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(aiodocker, "Docker", _Recorder)
    return clients


def _adapter(connection: ContainerConnectionRemote) -> DockerRuntimeAdapter:
    return DockerRuntimeAdapter(ContainerWorkspaceConfig(
        runtime="docker", connection=connection, reachability=ContainerReachabilityHostPort()
    ))


def _with_certificates(pki: _Pki, url: str = "tcp://127.0.0.1:2376", **fields) -> ContainerConnectionRemote:
    return ContainerConnectionRemote(url=url, **{"tls_ca": pki.ca, "tls_cert": pki.cert, "tls_key": pki.key, **fields})


@pytest.mark.parametrize("url", ["tcp://docker:2375", "https://docker:2376", "ssh://me@docker"])
async def test_without_certificates_the_url_is_used_as_it_is(made, url):
    await _adapter(ContainerConnectionRemote(url=url)).initialize()

    assert [(c.url, c.context, c.asked) for c in made] == [(url, None, 0)]


@pytest.mark.parametrize("url", ["tcp://docker:2376", "http://docker:2376", "https://docker:2376"])
async def test_certificates_turn_the_url_into_a_checked_https_one(made, pki, url):
    await _adapter(_with_certificates(pki, url)).initialize()

    (client,) = made
    assert client.url == "https://docker:2376" and client.asked == 1 and client.closed == 0
    assert client.context.check_hostname and client.context.verify_mode == ssl.CERT_REQUIRED
    assert len(client.context.get_ca_certs()) == 1


@pytest.mark.parametrize("given", ["tls_cert", "tls_key"])
async def test_half_a_pair_is_refused_when_saved_and_when_a_stored_row_connects(made, given):
    row = {
        "runtime": "docker",
        "connection": {"kind": "remote", "url": "tcp://docker:2376", given: "PEM"},
        "reachability": {"kind": "host_port"},
    }

    with pytest.raises(ValueError, match="needs both tls_cert and tls_key"):
        ContainerWorkspaceConfig.model_validate(row)
    stored = ContainerWorkspaceConfig.model_validate(row, context=stored_row_context())
    with pytest.raises(ConfigError, match="needs both tls_cert and tls_key"):
        await DockerRuntimeAdapter(stored).initialize()
    assert made == []


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"tls_ca": "not a certificate"}, r"CA certificate \(tls_ca\) for Docker at 127.0.0.1 cannot be read"),
        # OpenSSL answers this one with a TypeError, not an SSLError.
        (
            {"tls_ca": "-----BEGIN CERTIFICATE-----\n\u00e9\n-----END CERTIFICATE-----"},
            r"CA certificate \(tls_ca\) for Docker at 127.0.0.1 cannot be read",
        ),
        ({"tls_cert": "not a certificate"}, r"\(tls_cert, tls_key\) for Docker at 127.0.0.1 cannot be read"),
    ],
)
async def test_a_certificate_that_cannot_be_read_opens_nothing_and_leaves_no_file(
    made, pki, tmp_path, monkeypatch, fields, said
):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    with pytest.raises(ConfigError, match=said) as refused:
        await _adapter(_with_certificates(pki, **fields)).initialize()

    assert made == [] and list(scratch.iterdir()) == []
    assert "BEGIN" not in str(refused.value)


async def test_a_loaded_certificate_leaves_no_file(made, pki, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    await _adapter(_with_certificates(pki)).initialize()

    assert len(made) == 1 and list(scratch.iterdir()) == []


async def test_a_daemon_that_does_not_answer_waits_for_the_first_real_call(made, pki):
    aiodocker.Docker.answer = OSError("connection refused")

    await _adapter(_with_certificates(pki)).initialize()

    assert made[0].closed == 0


@pytest.mark.parametrize(
    ("answer", "raised"),
    [(ssl.SSLError(1, "bad handshake"), ConfigError), (asyncio.CancelledError(), asyncio.CancelledError)],
)
async def test_the_client_is_closed_when_the_first_request_ends_the_build(made, pki, answer, raised):
    aiodocker.Docker.answer = answer
    adapter = _adapter(_with_certificates(pki))

    with pytest.raises(raised):
        await adapter.initialize()

    assert made[0].closed == 1 and adapter._docker is None


@asynccontextmanager
async def _tls_docker(server: ssl.SSLContext):
    """Answers ``/version`` over TLS. Records are moved by hand: asyncio's own TLS server drops the alert it owes."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = server.wrap_bio(incoming, outgoing, server_side=True)

        async def step(call):
            while True:
                try:
                    return call()
                except ssl.SSLWantReadError:
                    writer.write(outgoing.read())
                    data = await reader.read(65536)
                    if not data:
                        raise ConnectionResetError from None
                    incoming.write(data)

        try:
            await step(tls.do_handshake)
            await step(lambda: tls.read(65536))
            body = b'{"ApiVersion": "1.43", "Version": "24.0"}'
            tls.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
            )
            writer.write(outgoing.read())
            await writer.drain()
        except ssl.SSLError:
            # Hand over the alert and read to the end: closing with unread bytes would reset the connection.
            writer.write(outgoing.read())
            writer.write_eof()
            with contextlib.suppress(ConnectionError):
                await reader.read()
        except ConnectionError:
            pass
        finally:
            writer.close()

    listener = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield f"tcp://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
    finally:
        listener.close()


async def _connect(connection: ContainerConnectionRemote) -> None:
    adapter = _adapter(connection)
    try:
        await adapter.initialize()
    finally:
        await adapter.aclose()


async def test_docker_takes_our_certificate(pki):
    pki.server.verify_mode = ssl.CERT_REQUIRED
    pki.server.load_verify_locations(cadata=pki.ca)

    async with _tls_docker(pki.server) as url:
        await _connect(_with_certificates(pki, url))


async def test_docker_that_wants_a_certificate_and_gets_none_is_said(pki):
    pki.server.verify_mode = ssl.CERT_REQUIRED
    pki.server.load_verify_locations(cadata=pki.ca)

    async with _tls_docker(pki.server) as url:
        with pytest.raises(ConfigError, match="Docker at 127.0.0.1 did not accept the certificate"):
            await _connect(ContainerConnectionRemote(url=url, tls_ca=pki.ca))


async def test_a_certificate_of_docker_that_our_ca_did_not_sign_is_said(pki, tmp_path):
    other = _Pki(tmp_path / "other")

    async with _tls_docker(other.server) as url:
        with pytest.raises(ConfigError, match="of Docker at 127.0.0.1 is not signed by the CA of this provider"):
            await _connect(ContainerConnectionRemote(url=url, tls_ca=pki.ca))
