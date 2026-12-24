"""A remote machine from joining to deleting: a real ``primer api`` process, a real ``primer-runner`` process
with a stand-in for Docker, over loopback, each in a throwaway home.

The cases run in the order of a machine's life, in one test, because each starts where the last one ended.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import signal
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from primer.workspace.remote.proof import public_key_text
from tests._support.remote_machine import end_group, until
from tests._support.remote_processes import Primer, Proxy, Runner

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="signals and process groups of a POSIX host")

_PROVIDER = "made-up-machine"
_TEMPLATE = "made-up-template"
_WORKSPACE = "ws-remote-1"
_FILES = f"/v1/workspaces/{_WORKSPACE}/files"
_BIG_BYTES = 40 * 1024 * 1024
_LOGIN = {"username": "owner", "password": "made-up-password-2f9c"}


class Site:
    """Primer, the runner, the proxy between them, a signed-in client, and the secrets the run produced."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.primer = Primer(base)
        self.runner = Runner(base)
        self.proxy = Proxy(self.primer.port)
        self.api = httpx.AsyncClient(base_url=self.primer.url, timeout=120)
        self.join_tokens: set[str] = set()
        self.runtime_tokens: set[str] = set()
        #: Where the slow ``whoami`` writes its pid, once it has started.
        self.slow_started = base / "slow-started"
        self.took: list[tuple[str, float]] = []

    async def call(self, method: str, path: str, *, ok: tuple[int, ...] = (200, 201, 204), **kwargs) -> httpx.Response:
        answer = await self.api.request(method, path, **kwargs)
        assert answer.status_code in ok, f"{method} {path} -> {answer.status_code}: {answer.text[:600]}"
        return answer

    async def command(self, command: str, **body) -> dict:
        path = f"/v1/workspaces/{_WORKSPACE}/diagnostic"
        return (await self.call("POST", path, json={"command": command, **body})).json()

    async def read(self, path: str) -> bytes:
        return (await self.call("GET", f"{_FILES}/download", params={"path": path})).content

    async def write(self, path: str, data: bytes) -> None:
        body = {"content": base64.b64encode(data).decode(), "encoding": "base64"}
        await self.call("PUT", _FILES, params={"path": path}, json=body)

    async def online(self) -> None:
        async def ready() -> bool:
            if self.runner.process.ended():
                raise AssertionError(f"the runner ended:\n{self.runner.process.text()[-3000:]}")
            answer = await self.api.get(f"/v1/workspace_providers/{_PROVIDER}/machine")
            body = answer.json() if answer.status_code == 200 else {}
            kinds = (body.get("report") or {}).get("kinds", [])
            return body.get("status") == "online" and any(k["kind"] == "container" and k["available"] for k in kinds)

        await until(ready, 40.0, "the machine to be online")

    async def reconnected(self, before: int) -> None:
        """The runner has connected again and a file operation goes through.

        The runner doubles its pause between tries (with jitter, up to a minute) until a connection has lasted a
        minute, so the limit is well above what a quick run needs.
        """
        await until(lambda: self.runner.connections() > before, 60.0, "the runner to connect again")

        async def answers() -> bool:
            with contextlib.suppress(httpx.HTTPError):
                return (await self.api.get(f"{_FILES}/download", params={"path": "kept.txt"})).status_code == 200
            return False

        await until(answers, 30.0, "the workspace to answer again")

    def note_runtime_tokens(self) -> None:
        for path in (self.runner.docker / "containers").glob("*.json"):
            self.runtime_tokens.add(json.loads(path.read_text())["token"])

    def pids(self) -> list[int]:
        found = [json.loads(p.read_text())["pid"] for p in (self.runner.docker / "containers").glob("*.json")]
        with contextlib.suppress(FileNotFoundError, ValueError):
            found.append(int(self.slow_started.read_text()))
        return found

    async def aclose(self) -> None:
        """End every process by its own pid, whatever state the test left them in."""
        await self.api.aclose()
        for process in (self.runner.process, self.primer.process):
            with contextlib.suppress(Exception):
                await process.stop(seconds=10)
        await self.proxy.aclose()
        for pid in self.pids():
            end_group(pid)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
async def site(tmp_path: Path) -> AsyncIterator[Site]:
    made = Site(tmp_path.resolve())
    try:
        await made.primer.start()
        await made.proxy.start()
        yield made
    finally:
        await made.aclose()


def _slow_whoami(site: Site) -> Path:
    """Put a ``whoami`` before the real one that, once told to, records its pid and sleeps."""
    folder = site.runner.docker / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    flag = site.base / "be-slow"
    program = folder / "whoami"
    program.write_text(
        f'#!/bin/sh\nif rm "{flag}" 2>/dev/null; then echo $$ > "{site.slow_started}"; exec sleep 40; fi\n'
        "exec /usr/bin/whoami\n"
    )
    program.chmod(0o755)
    return flag


async def _join(site: Site) -> None:
    await site.call("POST", "/v1/auth/register", json=_LOGIN)
    await site.call("POST", "/v1/auth/login", json=_LOGIN)
    row = {"id": _PROVIDER, "provider": "remote", "config": {"kind": "remote", "machine_name": "test machine"}}
    await site.call("POST", "/v1/workspace_providers", json=row)
    token = (await site.call("POST", f"/v1/workspace_providers/{_PROVIDER}/join_token")).json()["token"]
    site.join_tokens.add(token)
    await site.runner.join(f"http://127.0.0.1:{site.proxy.port}", token)
    site.runner.process.start()
    await site.online()
    other = {"token": token, "public_key": public_key_text(Ed25519PrivateKey.generate())}
    again = await site.api.post("/v1/runners/join", json=other)
    assert again.status_code == 401, f"the join token worked twice: {again.status_code}"


async def _create(site: Site) -> None:
    backend = {"kind": "container", "workdir": str(site.base / "machine-workspace")}
    template = {"id": _TEMPLATE, "description": "on the machine", "provider_id": _PROVIDER, "backend": backend}
    await site.call("POST", "/v1/workspace_templates", json=template)
    await site.call("POST", "/v1/workspaces", json={"template_id": _TEMPLATE, "id": _WORKSPACE})
    site.note_runtime_tokens()
    assert site.runtime_tokens, "the stand-in made no container"


async def _files_and_commands(site: Site) -> None:
    await site.write("kept.txt", b"written through primer\n")
    assert await site.read("kept.txt") == b"written through primer\n"
    assert (site.base / "machine-workspace" / "kept.txt").read_bytes() == b"written through primer\n"
    said = await site.command("echo hello from the machine")
    assert said["exit_code"] == 0 and said["stdout"] == "hello from the machine\n", said


async def _terminal(site: Site) -> None:
    cookie = "; ".join(f"{name}={value}" for name, value in site.api.cookies.items())
    url = f"{site.primer.url}/v1/workspaces/{_WORKSPACE}/terminal?cols=80&rows=24"
    async with aiohttp.ClientSession() as session, session.ws_connect(url, headers={"Cookie": cookie}) as ws:
        seen, code = b"", None
        async with asyncio.timeout(20):
            # Typed at once, before the shell shows its prompt: input that early must not be lost.
            await ws.send_bytes(b"echo term-$((6*7))\n")
            while b"term-42" not in seen:
                frame = await ws.receive()
                assert frame.type == aiohttp.WSMsgType.BINARY, f"the terminal closed early: {frame.type} {frame.data!r}"
                seen += frame.data
            await ws.send_bytes(b"exit\n")
            while code is None:
                frame = await ws.receive()
                if frame.type == aiohttp.WSMsgType.TEXT:
                    code = json.loads(frame.data)["exit"]
                elif frame.type != aiohttp.WSMsgType.BINARY:
                    break
    assert code == 0, f"the terminal ended without its exit status: {code}"


async def _big_file(site: Site) -> None:
    data = os.urandom(_BIG_BYTES)
    wanted = hashlib.sha256(data).hexdigest()
    await site.write("big.bin", data)
    on_machine = (site.base / "machine-workspace" / "big.bin").read_bytes()
    assert hashlib.sha256(on_machine).hexdigest() == wanted, "what reached the machine differs"
    assert hashlib.sha256(await site.read("big.bin")).hexdigest() == wanted, "what came back differs"


async def _runner_restart(site: Site) -> None:
    before = site.runner.connections()
    await site.runner.process.stop()
    offline = await site.api.get(f"{_FILES}/download", params={"path": "kept.txt"})
    assert offline.status_code >= 400, "a file came from a machine whose runner is stopped"
    site.runner.process.start()
    await site.reconnected(before)
    assert await site.read("kept.txt") == b"written through primer\n"
    assert (await site.command("echo after the runner"))["stdout"] == "after the runner\n"


async def _primer_restart(site: Site) -> None:
    before = site.runner.connections()
    await site.primer.process.stop()
    await site.primer.start()
    await site.reconnected(before)
    assert (await site.command("echo after primer"))["stdout"] == "after primer\n"


async def _cut_in_a_command(site: Site, slow: Path) -> None:
    before = site.runner.connections()
    slow.write_text("")
    path = f"/v1/workspaces/{_WORKSPACE}/diagnostic"
    running = asyncio.create_task(site.api.post(path, json={"command": "whoami", "timeout_seconds": 30}))
    await until(lambda: site.slow_started.exists() or running.done(), 15.0, "the slow command to start on the machine")
    assert site.slow_started.exists(), f"answered without starting: {running.result().status_code} {running.result().text[:600]}"
    cut_at = time.monotonic()
    assert site.proxy.cut() > 0, "the proxy had no connection to cut"
    try:
        answer = await asyncio.wait_for(running, 25)
    except TimeoutError:
        raise AssertionError("the command was still unanswered 25 s after the connection was cut") from None
    print(f"cut: answered {answer.status_code} after {time.monotonic() - cut_at:.1f} s: {answer.text[:300]}")
    assert answer.status_code == 503, f"not the answer for a lost connection: {answer.status_code} {answer.text[:600]}"
    problem = answer.json()
    assert problem["type"] == "/errors/workspace-unreachable", problem
    assert "before the command finished" in problem["detail"] and "may still be running" in problem["detail"], problem
    await site.reconnected(before)
    assert (await site.command("whoami"))["exit_code"] == 0


async def _delete(site: Site) -> None:
    await site.call("DELETE", f"/v1/workspaces/{_WORKSPACE}")
    record = site.runner.folder / "workspaces.json"
    await until(lambda: json.loads(record.read_text()) == [], 20.0, "the runner to forget the workspace")
    left = [*(site.runner.docker / "containers").iterdir(), *(site.runner.docker / "volumes").iterdir()]
    assert left == [], f"left on the machine: {left}"
    assert not (site.base / "machine-workspace").exists(), "the workspace's files are still on the machine"
    assert not list((site.runner.folder / "workspaces").glob("*")), "something is left in the runner's folder"


def _check_secrets(site: Site, *, invisible: set[str] | None = None) -> None:
    """Neither process's log or command line holds a secret of the run. Only names are ever printed.

    ``invisible`` names the secrets this kind carries somewhere no test can read (a local runtime's token goes
    over standard input to the runtime process), so they are left out of the missing-value check. The container
    test passes none and keeps checking every name.
    """
    key = (site.runner.folder / "key.pem").read_text().splitlines()
    secrets = {
        "join token": site.join_tokens,
        "machine key": {line for line in key if len(line) >= 20 and not line.startswith("-----")},
        "runtime token": site.runtime_tokens,
        "stream ticket": site.proxy.tokens - site.runtime_tokens,
    }
    invisible = invisible or set()
    missing = sorted(name for name, values in secrets.items() if not values and name not in invisible)
    assert missing == [], f"the test saw no value to look for: {missing}"
    logs = [site.primer.process.text(), site.runner.process.text(), site.runner.join_output]
    shown = [*site.primer.process.shown, *site.runner.process.shown]
    assert all(logs[:2]) and any("primer" in line for line in shown), "there is no log or command line to look in"
    leaked = sorted(
        name for name, values in secrets.items() if any(value in text for value in values for text in logs + shown)
    )
    print(f"secrets in logs or process arguments: {'yes' if leaked else 'no'}")
    assert leaked == []


@pytest.mark.timeout(240)
async def test_a_machine_from_joining_to_deleting(site: Site) -> None:
    slow = _slow_whoami(site)
    for step in (_join, _create, _files_and_commands, _terminal, _big_file, _runner_restart):
        await _timed(site, step)
    await _timed(site, _cut_in_a_command, slow)  # right after the runner's restart, while its pause is still short
    for step in (_primer_restart, _delete):
        await _timed(site, step)
    _check_secrets(site)
    print("seconds: " + ", ".join(f"{name} {seconds:.1f}" for name, seconds in site.took))


async def _timed(site: Site, step, *args) -> None:
    started = time.monotonic()
    print(f"step: {step.__name__.strip('_')}", flush=True)
    await step(site, *args)
    site.took.append((step.__name__.strip("_"), time.monotonic() - started))
