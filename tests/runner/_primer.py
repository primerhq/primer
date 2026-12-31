"""primer's side of the control connection for the runner's tests: a real WebSocket server in the test process,
and a stand-in for the machine's workspaces.

The test drives each connection by hand, so what primer says and when it closes is in the test's own words.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import ssl
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from primer.model.runner import (
    CONTROL_MESSAGES,
    CallMessage,
    ChallengeMessage,
    CreateParams,
    CreateResult,
    ResultMessage,
    WelcomeMessage,
)
from primer.model.workspace import ContainerTemplateConfig, MachineKind, WorkspaceTemplate


def create_params(workspace_id: str = "ws-1", env: dict[str, str] | None = None) -> dict[str, Any]:
    template = WorkspaceTemplate(
        id="t-1", provider_id="remote-1", description="test", backend=ContainerTemplateConfig()
    )
    return CreateParams(workspace_id=workspace_id, template=template, env=env or {}).model_dump(mode="json")


class Link:
    """One connection a runner opened, as primer holds it."""

    def __init__(self, ws: web.WebSocketResponse, headers: Any) -> None:
        self.ws = ws
        self.headers = headers
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.hello: Any = None

    async def send(self, message: Any) -> None:
        await self.ws.send_str(message.model_dump_json())

    async def frame(self) -> Any:
        async with asyncio.timeout(5):
            return await self.inbox.get()

    async def read(self) -> Any:
        frame = await self.frame()
        assert frame.type == WSMsgType.TEXT, frame
        return CONTROL_MESSAGES.validate_json(frame.data)

    async def send_call(self, call_id: str, method: str, params: dict[str, Any]) -> None:
        await self.send(CallMessage(id=call_id, method=method, params=params))

    async def call(self, call_id: str, method: str, params: dict[str, Any]) -> ResultMessage:
        await self.send_call(call_id, method, params)
        answer = await self.read()
        assert isinstance(answer, ResultMessage), answer
        return answer

    async def close(self, code: int) -> None:
        await self.ws.close(code=code)


async def _keep_reading(link: Link) -> web.WebSocketResponse:
    """Always reading, as primer does: a peer that closes gets its answer at once."""
    while True:
        frame = await link.ws.receive()
        link.inbox.put_nowait(frame)
        if frame.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
            return link.ws


async def _serve(app: web.Application, ssl_context: ssl.SSLContext | None = None) -> tuple[web.AppRunner, int]:
    """On a loopback port. Not aiohttp's TestServer: that cancels a handler as soon as the peer hangs up, which
    can be before the handler has read the close frame."""
    runner = web.AppRunner(app, shutdown_timeout=1.0)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_context).start()
    return runner, runner.addresses[0][1]


class FakeRuntime:
    """A workspace's runtime on this machine: a WebSocket server that keeps whatever it is sent."""

    def __init__(self, *, heartbeat: float | None = None) -> None:
        self._heartbeat = heartbeat  # the real runtime pings its peer and drops one that does not answer
        self.links: asyncio.Queue[Link] = asyncio.Queue()
        self.requests: list[Any] = []
        self.aborted: list[web.Request] = []
        self._links: list[Link] = []

    async def __aenter__(self) -> FakeRuntime:
        app = web.Application()
        app.router.add_get("/", self._connect)
        self._server, port = await _serve(app)
        self.url = f"ws://127.0.0.1:{port}/"
        return self

    async def __aexit__(self, *exc: object) -> None:
        for link in self._links:
            await link.ws.close()
        await self._server.cleanup()

    async def _connect(self, request: web.Request) -> web.WebSocketResponse:
        self.requests.append(request)
        ws = web.WebSocketResponse(max_msg_size=64 * 1024 * 1024, heartbeat=self._heartbeat)
        await ws.prepare(request)
        link = Link(ws, request.headers)
        link.request = request
        self._links.append(link)
        self.links.put_nowait(link)
        return await _keep_reading(link)

    async def link(self) -> Link:
        async with asyncio.timeout(5):
            return await self.links.get()


class FakePrimer:
    def __init__(self, *, ssl_context: ssl.SSLContext | None = None) -> None:
        self._ssl = ssl_context
        self._connections: asyncio.Queue[Link] = asyncio.Queue()
        self._links: list[Link] = []
        self.controls = 0
        self.joins: list[dict[str, Any]] = []
        self.join_answer: tuple[int, Any] = (200, {"provider_id": "remote-1", "machine_name": "office-pc"})
        self.longest_key = 4500  # 128 in a primer from before the ML-DSA keys
        self.new_keys: list[dict[str, Any]] = []
        self.key_answer = 204
        self.streams: asyncio.Queue[Link] = asyncio.Queue()
        self.stream_requests: list[Any] = []
        self.refuse_streams = False
        self.read_streams = asyncio.Event()  # cleared: a primer that is slow to take what a stream brings
        self.read_streams.set()

    async def __aenter__(self) -> FakePrimer:
        app = web.Application()
        app.router.add_get("/v1/runners/connect", self._connect)
        app.router.add_post("/v1/runners/join", self._join)
        app.router.add_post("/v1/runners/key", self._new_key)
        app.router.add_get("/v1/runners/streams", self._stream)
        self._server, port = await _serve(app, self._ssl)
        self.url = f"{'https' if self._ssl else 'http'}://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        for link in self._links:
            await link.ws.close()
        await self._server.cleanup()

    async def _join(self, request: web.Request) -> web.Response:
        self.joins.append(await request.json())
        status, body = self.join_answer
        if len(self.joins[-1]["public_key"]) > self.longest_key:
            status, body = 422, {}
        return web.json_response(body, status=status)

    async def _new_key(self, request: web.Request) -> web.Response:
        self.new_keys.append(await request.json())
        return web.Response(status=self.key_answer)

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        self.stream_requests.append(request.headers)
        if self.refuse_streams:
            return web.Response(status=401)
        ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        link = Link(ws, request.headers)
        self._links.append(link)
        self.streams.put_nowait(link)
        await self.read_streams.wait()
        return await _keep_reading(link)

    async def stream(self) -> Link:
        async with asyncio.timeout(5):
            return await self.streams.get()

    async def _connect(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        link = Link(ws, request.headers)
        self._links.append(link)
        self._connections.put_nowait(link)
        self.controls += 1
        return await _keep_reading(link)

    @property
    def connections(self) -> int:
        """How many control connections were opened."""
        return self.controls

    async def link(self) -> Link:
        async with asyncio.timeout(5):
            return await self._connections.get()

    async def joined(self, *, nonce: str = "nonce-1") -> Link:
        """The next connection, after challenge, hello and welcome."""
        link = await self.link()
        await link.send(ChallengeMessage(nonce=nonce))
        link.hello = await link.read()
        await link.send(WelcomeMessage(connection_id="c-1", primer_version="9.9.9"))
        return link


class FakeWorkspaces:
    """The part of ``MachineWorkspaces`` the control connection calls."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.release = asyncio.Event()
        self.raises: BaseException | None = None
        self.machine_kinds = [
            MachineKind(kind="local", available=False, reason="Not supported by this version"),
            MachineKind(kind="container", available=True),
        ]
        self.workspace_ids = ["ws-old"]
        self.address = ("ws://127.0.0.1:1/", "runtime-token-made-up")
        #: What the machine's report says about its own confinement (``report.sandbox``). A test that wants a
        #: machine that reported no level sets this to ``None``.
        self.sandbox_level: str | None = "sandbox-exec"

    async def create(self, params: CreateParams) -> CreateResult:
        self.events.append(f"creating {params.workspace_id}")
        if params.workspace_id.startswith("slow"):
            await self.release.wait()
        if self.raises is not None:
            raise self.raises
        self.events.append(f"created {params.workspace_id}")
        return CreateResult(instance_id=f"box-{params.workspace_id}", workspace_root="/workspace")

    async def destroy(self, workspace_id: str) -> None:
        if self.raises is not None:
            raise self.raises
        self.events.append(f"destroyed {workspace_id}")

    async def runtime(self, workspace_id: str, env: dict[str, str]) -> tuple[str, str]:
        if self.raises is not None:
            raise self.raises
        return self.address

    async def kinds(self) -> list[MachineKind]:
        return list(self.machine_kinds)

    def sandbox(self) -> str | None:
        return self.sandbox_level

    def ids(self) -> list[str]:
        return list(self.workspace_ids)

    def recent_ids(self) -> list[str]:
        # The fake's workspaces are never "recent": the control layer's report carries none.
        return []

    async def aclose(self) -> None:
        self.events.append("closed")


class Sleeps:
    """The injected sleep: records every wait asked for and returns only when the test says its time is up."""

    def __init__(self) -> None:
        self.asked: list[float] = []
        self._waiting: list[tuple[float, asyncio.Future[None]]] = []
        self._new = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.asked.append(seconds)
        future = asyncio.get_running_loop().create_future()
        self._waiting.append((seconds, future))
        self._new.set()
        await future

    async def wake(self, seconds: float) -> None:
        """Let the oldest wait of this length end, waiting for it to be asked for first."""
        async with asyncio.timeout(5):
            while True:
                for index, (asked, future) in enumerate(self._waiting):
                    if asked == seconds and not future.done():
                        del self._waiting[index]
                        future.set_result(None)
                        return
                self._new.clear()
                await self._new.wait()


def certificates(folder: Path, name: str | None = None) -> tuple[Path, ssl.SSLContext]:
    """A private certificate authority on disk, and a server context for ``name`` (127.0.0.1) signed by it. ``leaf.pem``
    holds the server's certificate and its key.
    """
    now = datetime.datetime.now(datetime.UTC)
    day = datetime.timedelta(days=1)

    def build(name: str, key, issuer_name: str, issuer_key, *, authority: bool, extension=None):
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - day)
            .not_valid_after(now + day)
            .add_extension(x509.BasicConstraints(ca=authority, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False
            )
        )
        if extension is not None:
            builder = builder.add_extension(extension, critical=False)
        return builder.sign(issuer_key, hashes.SHA256())

    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = build("test ca", ca_key, "test ca", ca_key, authority=True)
    address = x509.SubjectAlternativeName(
        [x509.DNSName(name) if name else x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    )
    leaf = build("primer", key, "test ca", ca_key, authority=False, extension=address)

    pem = serialization.Encoding.PEM
    (folder / "ca.pem").write_bytes(ca.public_bytes(pem))
    (folder / "leaf.pem").write_bytes(
        leaf.public_bytes(pem)
        + key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(folder / "leaf.pem")
    return folder / "ca.pem", context
