"""A primer API on a loopback port, and a runner the test drives by hand.

The server is a real uvicorn in the test's own loop: close codes, denial responses, backpressure and the access log
are then the ones a deployment has.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import uvicorn
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from fastapi import FastAPI

from primer.api.registries import ProviderRegistry
from primer.model.provider import SqliteConfig
from primer.model.runner import (
    CONTROL_MESSAGES,
    PROTOCOL,
    CallMessage,
    ChallengeMessage,
    HelloMessage,
    ResultError,
    ResultMessage,
    RunnerMachine,
    RunnerReport,
    WelcomeMessage,
)
from primer.model.workspace import (
    RemoteWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
)
from primer.runner.control import Identity, run_control
from primer.runner.settings import RunnerSettings
from primer.storage.sqlite import SqliteStorageProvider
from primer.workspace.remote.hub import MachineHub
from primer.workspace.remote.proof import MachineKey, public_key_text, sign_challenge
from tests._support.app import create_test_app

REPORT = RunnerReport(runner_version="1.0.0", os="Linux 6", arch="x86_64")


async def _nothing(_provider_id: str) -> None:
    return None


@dataclass
class Primer:
    """One API process: the app, its hub, its storage and where it listens."""

    app: FastAPI
    hub: MachineHub
    storage: SqliteStorageProvider
    url: str

    async def row(self, provider_id: str = "remote-1") -> RunnerMachine:
        return await self.storage.get_storage(RunnerMachine).get(provider_id)


@contextlib.asynccontextmanager
async def database(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "primer.sqlite"))
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


@contextlib.asynccontextmanager
async def serving(app: FastAPI, certificate: Path | None = None) -> AsyncIterator[str]:
    """``app`` on a loopback port; its address. Over https with ``certificate``, a file that also holds its key."""
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=0, lifespan="off", log_config=None, log_level="debug",
            ssl_certfile=certificate, ssl_keyfile=certificate,
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        yield f"http{'s' if certificate else ''}://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


def test_app(storage: SqliteStorageProvider) -> FastAPI:
    fake = lambda _row: object()  # noqa: E731
    registry = ProviderRegistry(
        storage, llm_factory=fake, embedder_factory=fake, cross_encoder_factory=fake, toolset_factory=fake
    )
    return create_test_app(storage_provider=storage, provider_registry=registry)


test_app.__test__ = False  # a helper, not a test


@contextlib.asynccontextmanager
async def primer(
    storage: SqliteStorageProvider,
    *,
    owner_url: Callable[[str], str] | None = None,
    certificate: Path | None = None,
    **hub_options: Any,
) -> AsyncIterator[Primer]:
    """One API process on ``storage``. Its hub learns the address it listens on, and uses the test's short times."""
    app = test_app(storage)
    async with serving(app, certificate) as url:
        hub = MachineHub(
            storage,
            owner_url=(lambda: owner_url(url)) if owner_url else (lambda: url),
            secret=app.state.session_secret,
            on_connected=_nothing,
            **hub_options,
        )
        app.state.machine_hub = hub
        try:
            yield Primer(app, hub, storage, url)
        finally:
            await hub.aclose()


async def machine(
    storage: SqliteStorageProvider,
    provider_id: str = "remote-1",
    *,
    name: str = "mac-mini",
    kind: type[MachineKey] = MLDSA65PrivateKey,
) -> MachineKey:
    """A joined machine: its provider row, its machine row and the key the test signs with."""
    key = kind.generate()
    await storage.get_storage(WorkspaceProvider).create(
        WorkspaceProvider(
            id=provider_id, provider=WorkspaceProviderType.REMOTE, config=RemoteWorkspaceConfig(machine_name=name)
        )
    )
    await storage.get_storage(RunnerMachine).create(RunnerMachine(id=provider_id, public_key=public_key_text(key)))
    return key


class Runner:
    """A runner's control connection, one message at a time."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.welcome: WelcomeMessage | None = None

    @classmethod
    async def dial(cls, session: aiohttp.ClientSession, url: str) -> tuple[Runner, ChallengeMessage]:
        ws = await session.ws_connect(f"{url}/v1/runners/connect", max_msg_size=4 * 1024 * 1024)
        runner = cls(ws)
        challenge = await runner.read()
        assert isinstance(challenge, ChallengeMessage), challenge
        return runner, challenge

    @classmethod
    async def connect(
        cls,
        session: aiohttp.ClientSession,
        url: str,
        key: MachineKey,
        provider_id: str = "remote-1",
        *,
        report: RunnerReport = REPORT,
    ) -> Runner:
        runner, challenge = await cls.dial(session, url)
        await runner.send(
            HelloMessage(
                provider_id=provider_id,
                protocol=PROTOCOL,
                signature=sign_challenge(key, provider_id, challenge.nonce),
                report=report,
            )
        )
        welcome = await runner.read()
        assert isinstance(welcome, WelcomeMessage), welcome
        runner.welcome = welcome
        return runner

    async def send(self, message: Any) -> None:
        await self.ws.send_str(message.model_dump_json())

    async def read(self) -> Any:
        async with asyncio.timeout(5):
            frame = await self.ws.receive()
        assert frame.type == aiohttp.WSMsgType.TEXT, frame
        return CONTROL_MESSAGES.validate_json(frame.data)

    async def call(self) -> CallMessage:
        message = await self.read()
        assert isinstance(message, CallMessage), message
        return message

    async def answer(self, call: CallMessage, value: Any = None) -> None:
        await self.send(ResultMessage(id=call.id, ok=True, value=value))

    async def refuse(self, call: CallMessage, code: str, message: str = "no") -> None:
        await self.send(ResultMessage(id=call.id, ok=False, error=ResultError(code=code, message=message)))

    async def closed(self) -> int:
        """The code primer closed this connection with."""
        async with asyncio.timeout(5):
            while True:
                frame = await self.ws.receive()
                if frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    return self.ws.close_code


async def eventually(check: Callable[[], Any], seconds: float = 5.0) -> None:
    """Wait until the async ``check`` answers something true."""
    async with asyncio.timeout(seconds):
        while not await check():
            await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def running(
    api: Primer, key: MachineKey, tmp_path: Path, workspaces: Any, *, key_folder: Path | None = None
) -> AsyncIterator[asyncio.Task]:
    """``primer-runner start`` against ``api``, over ``workspaces``, until the test ends."""
    stop = asyncio.Event()
    identity = Identity(provider_id="remote-1", machine_name="mac-mini", private_key=key)
    settings = RunnerSettings(primer_url=api.url, root=tmp_path / "root")
    task = asyncio.create_task(run_control(settings, identity, workspaces, stop=stop, key_folder=key_folder))
    try:

        async def connected() -> bool:
            return api.hub.connected("remote-1")

        await eventually(connected)
        yield task
    finally:
        stop.set()
        async with asyncio.timeout(10):
            await task
