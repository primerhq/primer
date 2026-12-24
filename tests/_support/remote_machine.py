"""Stand-ins for Docker on a remote machine: every workspace on it is one real runtime server.

``MachineStandIn`` replaces the machine's workspaces, for in-process tests of the control and stream code.
``StandInDocker`` replaces only Docker, under the real ``MachineWorkspaces``, for tests that run a real
``primer-runner`` process: ``python -m tests._support.remote_machine DOCKER_FOLDER <primer-runner arguments>``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from primer.int.sandbox import Sandbox
from primer.model.runner import CreateParams, CreateResult
from primer.workspace.runtime.adapter import ContainerRuntimeAdapter
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer.workspace.runtime.ws_sandbox import WSSandbox

from tests.runner._primer import FakeWorkspaces

RUNTIME_TOKEN = "made-up-runtime-token"
REPO = Path(__file__).resolve().parents[2]
_READY_SECONDS = 20.0


class MachineStandIn(FakeWorkspaces):
    """The machine's workspaces (``MachineWorkspaces`` as the control connection uses it). Set ``*_raises`` to make the
    machine refuse, clear ``*_waits`` to make it slow; ``asked_for_runtime`` lists the streams it was asked to open."""

    def __init__(self, runtime_url: str) -> None:
        super().__init__()
        self.address = (runtime_url, RUNTIME_TOKEN)
        self.created: list[CreateParams] = []
        self.asked_for_runtime: list[str] = []
        self.create_raises: BaseException | None = None
        self.destroy_raises: BaseException | None = None
        self.runtime_raises: BaseException | None = None
        self.destroy_waits = asyncio.Event()
        self.destroy_waits.set()
        self.runtime_waits = asyncio.Event()
        self.runtime_waits.set()

    async def create(self, params: CreateParams) -> CreateResult:
        self.created.append(params)
        if self.create_raises is not None:
            raise self.create_raises
        return await super().create(params)

    async def destroy(self, workspace_id: str) -> None:
        self.events.append(f"destroying {workspace_id}")
        await self.destroy_waits.wait()
        if self.destroy_raises is not None:
            raise self.destroy_raises
        await super().destroy(workspace_id)

    async def runtime(self, workspace_id: str, env: dict[str, str]) -> tuple[str, str]:
        self.asked_for_runtime.append(workspace_id)
        await self.runtime_waits.wait()
        if self.runtime_raises is not None:
            raise self.runtime_raises
        return await super().runtime(workspace_id, env)


class _UnsetType:
    pass


_UNSET = _UnsetType()


@contextlib.asynccontextmanager
async def runtime_server(root: Path, *, hello_root: str | None | _UnsetType = _UNSET) -> AsyncIterator[str]:
    """The workspace runtime over ``root`` on a loopback port; its WebSocket address.

    ``hello_root`` (tests only): what the hello answer says its workspace root is. ``None`` stands in for a
    runtime that does not send the key; a string stands in for one that says something else. The default is the
    REAL runtime (``primer_runtime.server``), which says the folder it was built with; an override runs a small
    stand-in that speaks the same handshake and nothing else, because only the hello answer is under test."""
    from primer_runtime.server import build_app  # type: ignore[import-untyped]

    if hello_root is _UNSET:
        server = TestServer(build_app(token=RUNTIME_TOKEN, workspace_root=str(root)))
        await server.start_server()
        try:
            yield str(server.make_url("/")).replace("http://", "ws://")
        finally:
            await server.close()
        return

    async with _hello_stand_in(hello_root) as url:
        yield url


@contextlib.asynccontextmanager
async def _hello_stand_in(hello_root: str | None) -> AsyncIterator[str]:
    """A runtime-shaped server that answers only the hello, with the root the test wants (or no key)."""
    app = web.Application()
    app[_HELLO_ROOT_KEY] = hello_root
    app.router.add_get("/", _hello_only)
    runner = web.AppRunner(app, shutdown_timeout=1.0)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"ws://127.0.0.1:{runner.addresses[0][1]}/"
    finally:
        await runner.cleanup()


#: The stand-in's app key for the root its hello answer says (``None``: no key, a runtime that sends none).
_HELLO_ROOT_KEY: web.AppKey[str | None] = web.AppKey("hello_root", str | None)


async def _hello_only(request: web.Request) -> web.WebSocketResponse:
    """The handshake and nothing else: one hello in, one answer out."""
    ws = web.WebSocketResponse(max_msg_size=1024 * 1024)
    await ws.prepare(request)
    frame = await ws.receive()
    if frame.type == WSMsgType.TEXT:
        data = json.loads(frame.data)
        result: dict[str, object] = {"protocol": "1.8", "runtime": "test-stand-in"}
        if data.get("op") == "hello":
            root = request.app[_HELLO_ROOT_KEY]
            if root is not None:
                result["workspace_root"] = root
            await ws.send_str(json.dumps({"req_id": data.get("req_id", 0), "ok": True, "result": result}))
    await ws.close()
    return ws


def free_port() -> int:
    """A loopback port nothing listens on now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def alive(pid: int) -> bool:
    """Whether ``pid`` is running (a child that ended and was not waited for counts as ended)."""
    with contextlib.suppress(ChildProcessError):
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def until(ready, seconds: float, what: str) -> None:
    """Poll ``ready`` (sync or async) until it answers true."""
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        answer = ready()
        if asyncio.iscoroutine(answer):
            answer = await answer
        if answer:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError(f"gave up after {seconds:g} s: {what}")
        await asyncio.sleep(0.1)


def end_group(pid: int, sig: int = signal.SIGKILL) -> None:
    """Signal the process group ``pid`` leads (each process here is started as the leader of its own)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


class _Container:
    """What a sandbox calls to stop or remove its container."""

    def __init__(self, docker: StandInDocker, name: str) -> None:
        self._docker, self._name = docker, name

    async def stop(self) -> None:
        await self._docker.end(self._name)

    async def remove(self) -> None:
        await self._docker.end(self._name)
        self._docker.record_path(self._name).unlink(missing_ok=True)


class StandInDocker(ContainerRuntimeAdapter):
    """Docker for a test machine. A "container" is one runtime server process over its workdir, which outlives the
    runner as a container would; its record is a file in ``folder``. The volume is the workdir itself, and it must
    lie inside ``folder``'s parent, the test's own folder, so nothing else on the machine is ever removed."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        for sub in ("containers", "volumes", "bin", "home"):
            (folder / sub).mkdir(parents=True, exist_ok=True)

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def engine_version(self) -> str:
        return "stand-in"

    def record_path(self, name: str) -> Path:
        return self.folder / "containers" / f"{name}.json"

    def record(self, name: str) -> dict | None:
        try:
            return json.loads(self.record_path(name).read_text())
        except FileNotFoundError:
            return None

    def records(self) -> list[dict]:
        return [json.loads(path.read_text()) for path in (self.folder / "containers").glob("*.json")]

    def _volume(self, name: str) -> Path:
        return self.folder / "volumes" / name

    async def container_exists(self, name: str) -> bool:
        return self.record(name) is not None

    async def volume_exists(self, volume_name: str) -> bool:
        return self._volume(volume_name).exists()

    async def create_sandbox(
        self, *, name: str, env: dict[str, str], workdir: str, volume_name: str, token: str, **_ignored: object,
    ) -> Sandbox:
        root = Path(workdir).resolve()
        if not root.is_relative_to(self.folder.parent.resolve()):
            raise ValueError("the stand-in only runs workspaces inside the test's own folder")
        root.mkdir(parents=True, exist_ok=True)
        self._volume(volume_name).write_text(str(root))
        record = {"name": name, "port": free_port(), "token": token, "workdir": str(root), "env": env}
        await self._start(record)
        return await self._connect(record)

    async def get_sandbox(self, name: str) -> Sandbox | None:
        record = self.record(name)
        if record is None:
            return None
        if not alive(record["pid"]):
            await self._start(record)
        return await self._connect(record)

    async def list_sandboxes(self) -> list[str]:
        return sorted(record["name"] for record in self.records())

    async def remove_volume(self, name: str) -> None:
        marker = self._volume(name)
        if not marker.exists():
            return
        root = Path(marker.read_text())
        if root.is_relative_to(self.folder.parent.resolve()):
            await asyncio.to_thread(shutil.rmtree, root, ignore_errors=True)
        marker.unlink(missing_ok=True)

    async def remove_by_name(self, name: str, volume_name: str) -> bool:
        existed = self.record(name) is not None or self._volume(volume_name).exists()
        await _Container(self, name).remove()
        await self.remove_volume(volume_name)
        return existed

    async def end(self, name: str) -> None:
        record = self.record(name)
        if record is None:
            return
        end_group(record["pid"], signal.SIGTERM)
        try:
            await until(lambda: not alive(record["pid"]), 5.0, f"runtime of {name} to end")
        except TimeoutError:
            end_group(record["pid"])

    async def _start(self, record: dict) -> None:
        env = {
            **record["env"],
            # ``bin`` first, so a test can stand in front of a program a command runs.
            "PATH": f"{self.folder / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.folder / "home"),
            "PYTHONPATH": f"{REPO}:{REPO / 'runtime'}",
            "PRIMER_RUNTIME_TOKEN": record["token"],
            "WORKSPACE_ROOT": record["workdir"],
            "RUNTIME_HOST": "127.0.0.1",
            "RUNTIME_PORT": str(record["port"]),
        }
        with open(self.folder / f"{record['name']}.log", "ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "primer_runtime"],
                env=env, cwd=record["workdir"], stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        record["pid"] = process.pid
        self.record_path(record["name"]).write_text(json.dumps(record))

    async def _connect(self, record: dict) -> Sandbox:
        deadline = asyncio.get_running_loop().time() + _READY_SECONDS
        while True:
            client = RuntimeClient(url=f"ws://127.0.0.1:{record['port']}/", token=record["token"])
            try:
                await client.connect()
                break
            except Exception:
                await client.aclose()
                if not alive(record["pid"]) or asyncio.get_running_loop().time() > deadline:
                    raise
                await asyncio.sleep(0.1)
        sandbox = WSSandbox(
            runtime_client=client, container_id=record["name"], workspace_root=record["workdir"],
            container_handle=_Container(self, record["name"]),
        )
        sandbox.mapped_host_port = record["port"]  # type: ignore[attr-defined]
        sandbox.recovered_token = record["token"]  # type: ignore[attr-defined]
        return sandbox


def main() -> None:
    """The real ``primer-runner``, with :class:`StandInDocker` for its Docker."""
    from primer.runner import cli
    from primer.runner.workspaces import MachineWorkspaces

    docker = Path(sys.argv.pop(1))
    cli._workspaces = lambda settings, folder: MachineWorkspaces(settings, folder, adapter=StandInDocker(docker))
    cli.app()


__all__ = ["REPO", "RUNTIME_TOKEN", "MachineStandIn", "StandInDocker", "alive", "end_group", "free_port",
           "runtime_server", "until"]


if __name__ == "__main__":
    main()
