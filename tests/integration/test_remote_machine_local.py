"""A remote machine of the ``local`` kind, from joining to deleting: a real ``primer api`` process and a real
``primer-runner`` process (no Docker, no engine), over loopback, each in a throwaway home.

The machine's workspaces are real folders under the runner's workspaces folder, each confined by the machine's
own sandbox. The cases run in the order of a workspace's life, in one test, because each starts where the last
one ended.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from primer.workspace.local.confine import ExecIsolation, _detect_level, discard_workspace_temp
from tests._support.model_profiles import agent_model, seed_llm_provider, seed_profile
from tests._support.remote_machine import alive, end_group, until
from tests._support.remote_processes import Primer, Proxy, Runner
from tests.integration.test_remote_machine import _LOGIN, _check_secrets, _terminal, _timed, Site

pytestmark = pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="macOS and Linux only")

_PROVIDER = "made-up-machine"
_TEMPLATE = "made-up-template"
_WORKSPACE = "ws-remote-1"
_FILES = f"/v1/workspaces/{_WORKSPACE}/files"
_SESSION = f"/v1/workspaces/{_WORKSPACE}/sessions"
_WATCH_KEY = f"watch:{_WORKSPACE}:call-watch"
#: The marker sits in the runner's OWN folder, beside its key: the rule shown is that a confined workspace sees
#: neither that folder nor the marker in it.
_MARKER = "hidden-marker.txt"
_MARKER_TEXT = "made-up marker of the machine's own folder\n"


class LocalSite(Site):
    """The machine of the local kind: the runner runs the real entry point, needs no engine, and keeps its
    workspaces under a folder of the runner's folder. The machine's own folder holds a marker file no sandboxed
    workspace may read; the test reads it as the control."""

    def __init__(self, base: Path) -> None:
        self.base = base
        # The test park endpoint of this primer only; nothing else about it changes.
        self.primer = Primer(base, env_extra={"PRIMER_ENABLE_TEST_ENDPOINTS": "1"})
        self.runner = Runner(base, local=True)
        self.proxy = Proxy(self.primer.port)
        self.api = httpx.AsyncClient(base_url=self.primer.url, timeout=120)
        self.join_tokens: set[str] = set()
        self.runtime_tokens: set[str] = set()
        self.slow_started = base / "slow-started"
        self.took: list[tuple[str, float]] = []
        self.marker = self.runner.folder / _MARKER
        self.runtime_pid: int | None = None

    async def aclose(self) -> None:
        await self.api.aclose()
        for process in (self.runner.process, self.primer.process):
            with contextlib.suppress(Exception):
                await process.stop(seconds=10)
        await self.proxy.aclose()
        if self.runtime_pid is not None:
            end_group(self.runtime_pid)
        # A failed run leaves the workspace's temp link in the shared temp folder; only _delete removes it.
        discard_workspace_temp(self.runner.folder / "workspaces" / _WORKSPACE)

    async def online(self) -> None:
        """The machine is online when its report names the local kind available, with a sandbox in use."""
        async def ready() -> bool:
            if self.runner.process.ended():
                raise AssertionError(f"the runner ended:\n{self.runner.process.text()[-3000:]}")
            answer = await self.api.get(f"/v1/workspace_providers/{_PROVIDER}/machine")
            body = answer.json() if answer.status_code == 200 else {}
            kinds = (body.get("report") or {}).get("kinds", [])
            return body.get("status") == "online" and any(k["kind"] == "local" and k["available"] for k in kinds)

        await until(ready, 60.0, "the machine to be online")
        answer = await self.api.get(f"/v1/workspace_providers/{_PROVIDER}/machine")
        report = answer.json().get("report") or {}
        assert report.get("sandbox") in ("sandbox-exec", "bwrap"), (
            f"the machine came online without a sandbox: {report}"
        )

    def note_runtime_tokens(self) -> None:
        """The local runtime's token goes over standard input to the runtime process, so no test can see it."""

    def pids(self) -> list[int]:
        return []  # the local kind leaves no record to read a pid from


@pytest.fixture
async def local_site(tmp_path: Path) -> AsyncIterator[LocalSite]:
    if _detect_level() is ExecIsolation.UNAVAILABLE:
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    made = LocalSite(tmp_path.resolve())
    try:
        await made.primer.start()
        await made.proxy.start()
        yield made
    finally:
        await made.aclose()


async def _join(site: LocalSite) -> None:
    await site.call("POST", "/v1/auth/register", json=_LOGIN)
    await site.call("POST", "/v1/auth/login", json=_LOGIN)
    row = {"id": _PROVIDER, "provider": "remote", "config": {"kind": "remote", "machine_name": "test machine"}}
    await site.call("POST", "/v1/workspace_providers", json=row)
    token = (await site.call("POST", f"/v1/workspace_providers/{_PROVIDER}/join_token")).json()["token"]
    site.join_tokens.add(token)
    await site.runner.join(f"http://127.0.0.1:{site.proxy.port}", token)
    site.marker.write_text(_MARKER_TEXT)
    site.runner.process.start()
    await site.online()
    other = {"token": token, "public_key": _fresh_public_key()}
    again = await site.api.post("/v1/runners/join", json=other)
    assert again.status_code == 401, f"the join token worked twice: {again.status_code}"


def _fresh_public_key() -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from primer.workspace.remote.proof import public_key_text

    return public_key_text(Ed25519PrivateKey.generate())


async def _create(site: LocalSite) -> None:
    backend = {"kind": "local"}
    template = {"id": _TEMPLATE, "description": "on the machine", "provider_id": _PROVIDER, "backend": backend}
    await site.call("POST", "/v1/workspace_templates", json=template)
    await site.call("POST", "/v1/workspaces", json={"template_id": _TEMPLATE, "id": _WORKSPACE})


async def _files_and_commands(site: LocalSite) -> None:
    await site.write("kept.txt", b"written through primer\n")
    assert await site.read("kept.txt") == b"written through primer\n"
    on_machine = site.runner.folder / "workspaces" / _WORKSPACE / "kept.txt"
    assert on_machine.read_bytes() == b"written through primer\n", "what primer wrote is not the file on the machine"
    said = await site.command("echo hello from the machine")
    assert said["exit_code"] == 0 and said["stdout"] == "hello from the machine\n", said
    _note_runtime_pid(site)


async def _sandbox_is_on(site: LocalSite) -> None:
    """The control reads the marker from the test's side, and a workspace command lists its own folder; the same
    command asked for the machine's own folder and the workspaces folder sees none of the machine's own entries.

    The diagnostic route allows only ``echo pwd whoami uname ls printenv``, so the check is a listing, not a read:
    a confined command sees neither the folder's own entries nor the marker. The file's own bytes are proven through
    the files route above (``read``), which is not the diagnostic whitelist. Linux hides a folder with an empty
    tmpfs, so its listing succeeds and is empty of the machine's entries: the check is on the names, not on the
    exit codes (as tests/runner/test_local_workspaces.py does). The workspace's own name is not hidden from it.
    This shows that a sandbox is on. That the machine's own folder is hidden wherever it lives is proven there:
    this test's folder is under the system's temp folder, which a workspace may not read anyway.
    """
    assert site.marker.read_text() == _MARKER_TEXT, "the control cannot read its own marker"
    other = site.runner.folder / "workspaces" / "ws-other"
    other.mkdir()
    try:
        mine = await site.command(f"ls {site.runner.folder / 'workspaces' / _WORKSPACE}")
        assert mine["exit_code"] == 0 and "kept.txt" in mine["stdout"], mine
        # The marker asked by its own name: no sandbox lists it, whatever it answers.
        asked_marker = await site.command(f"ls {site.runner.folder / _MARKER}")
        assert asked_marker["exit_code"] != 0, f"the workspace listed the marker by name: {asked_marker}"
        asked = await site.command(f"ls {site.runner.folder}")
        hidden = {"hidden-marker.txt", "ws-other", "key.pem", "identity.json", "workspaces.json"}
        assert not hidden & set(asked["stdout"].split()), f"the workspace saw the machine's own entries: {asked}"
        asked_root = await site.command(f"ls {site.runner.folder / 'workspaces'}")
        entries = set(asked_root["stdout"].split())
        assert not hidden & entries, f"the workspace saw the workspaces folder's entries: {asked_root}"
    finally:
        shutil.rmtree(other, ignore_errors=True)


def _free_port() -> int:
    """A port nobody holds: bind it, read the number, close it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _watch_reaches(site: LocalSite) -> None:
    """A file made on disk in the workspace's folder reaches the watcher primer keeps for a parked watch.

    The park stands in for the agent turn that parked on ``watch_files`` (the row a real park leaves, stamped
    through the real model); what is proven is the machine side: primer resolves the remote local workspace to
    its runtime's watch, sees the change, and wakes the park with the change list.
    """
    await seed_llm_provider(
        site.api,
        {"id": "made-up-llm", "provider": "ollama", "config": {"url": f"http://127.0.0.1:{_free_port()}"},
         "models": [{"name": "fake-model"}], "limits": {"max_concurrency": 1}},
    )
    await seed_profile(site.api, "made-up-llm", "fake-model")
    agent_id = "made-up-watcher-agent"
    await site.call("POST", "/v1/agents", json={
        "id": agent_id, "description": "the watcher probe", "model": agent_model("made-up-llm", "fake-model"),
    })
    created = await site.call("POST", _SESSION, json={
        "binding": {"kind": "agent", "agent_id": agent_id}, "auto_start": False,
    })
    session_id = created.json()["id"]
    watched = site.runner.folder / "workspaces" / _WORKSPACE / "watched.txt"
    # Remove any watched.txt from a previous run, so the first write is a creation, not a modification.
    watched.unlink(missing_ok=True)
    try:
        await _park_watch(site.api, session_id)
        # The wake is read from the durable event log, not from the row: the flip to ``resumable`` lives on the row
        # for milliseconds before the worker claims the session and clears the park fields (the e2e watcher test
        # polls the database in a tight loop for exactly that reason). ``emit_session_wake`` appends a
        # ``session.wake`` event carrying the same payload, and the run's user is the first account, an admin, so
        # the event is readable.
        # The event's own ``event_key`` is redacted on read (it ends in ``key``, a secret-name defence), so the wake
        # is found by the change it carries: ``watched.txt`` is this watch's only path, and nothing else in the run
        # writes it.
        async def wake_event() -> dict | None:
            answer = await site.api.get("/v1/events", params={"event_type": "session.wake", "limit": 200})
            if answer.status_code != 200:
                return None
            for item in reversed(answer.json()["items"]):
                changes = ((item["payload"] or {}).get("wake_payload") or {}).get("changes") or []
                if any(change.get("path") == "watched.txt" for change in changes):
                    return item
            return None
        # The watcher's baseline walk and the subscription's arming take time the test cannot see, so the file is
        # rewritten with new content every second while polling: whichever write lands after the baseline is a
        # change, and one of them must land within the 30 s budget.
        wake: dict | None = None
        deadline = time.monotonic() + 30.0
        while wake is None:
            watched.write_text(f"made on disk {time.monotonic_ns()}\n")
            wake = await wake_event()
            if wake is not None or time.monotonic() > deadline:
                break
            await asyncio.sleep(1.0)
        assert wake is not None, "the watch never woke the park: no session.wake event carrying 'watched.txt'"
        changes = wake["payload"]["wake_payload"]["changes"]
        assert [change["path"] for change in changes] == ["watched.txt"], changes
        # The bus payload speaks past tense (the probe's "create" becomes "created").
        assert changes[0]["event_type"] in ("created", "modified"), changes

        async def woken() -> bool:
            row = await site.api.get(f"/v1/sessions/{session_id}")
            return row.status_code == 200 and row.json()["parked_status"] != "parked"

        await until(woken, 20.0, "the parked session to wake")
    finally:
        await site.call("DELETE", f"{_SESSION}/{session_id}", ok=(204,))


async def _park_watch(api, session_id: str) -> None:
    """Stamp the park a real ``watch_files`` yield leaves on the row, through the test park endpoint."""
    now = datetime.datetime.now(datetime.timezone.utc)
    body = {
        "parked_state": {
            "schema_version": 1,
            "tool_call_id": "call-watch",
            "started_at": now.isoformat(),
            "yielded": {
                "tool_name": "watch_files",
                "event_key": _WATCH_KEY,
                "timeout": 300.0,
                "resume_metadata": {
                    "paths": ["watched.txt"],
                    "batch_window_ms": 250,
                    "workspace_id": _WORKSPACE,
                    "tool_call_id": "call-watch",
                },
            },
            "llm_messages": [],
            "turn_no": 0,
        },
        "parked_event_key": _WATCH_KEY,
        "parked_until": (now + datetime.timedelta(seconds=300)).isoformat(),
    }
    answer = await api.post(f"/v1/_test/park_session/{session_id}", json=body)
    assert answer.status_code == 200, answer.text


async def _runner_restart(site: LocalSite) -> None:
    before = site.runner.connections()
    old_runtime = site.runtime_pid
    assert old_runtime is not None, "the test never saw the workspace's runtime before the restart"
    await site.runner.process.stop()
    offline = await site.api.get(f"{_FILES}/download", params={"path": "kept.txt"})
    assert offline.status_code == 503, f"a file came from a machine whose runner is stopped: {offline.status_code}"
    # A polite stop ends the runner's runtimes with it: the old runtime is gone before the runner starts again.
    await until(lambda: not alive(old_runtime), 20.0, "the old runtime to end with the runner")
    site.runner.process.start()
    await until(lambda: site.runner.connections() > before, 60.0, "the runner to connect again")
    await until(lambda: _answers(site), 30.0, "the workspace to answer again")
    assert await site.read("kept.txt") == b"written through primer\n"
    assert (await site.command("echo after the runner"))["stdout"] == "after the runner\n"
    _note_runtime_pid(site, changed=True)


async def _answers(site: LocalSite) -> bool:
    with contextlib.suppress(Exception):
        return (await site.api.get(f"{_FILES}/download", params={"path": "kept.txt"})).status_code == 200
    return False


async def _runner_killed(site: LocalSite) -> None:
    """The runner is killed by its own pid only: the runtime it started ends by itself, then everything works.

    The kill is SIGKILL on the runner's own pid, nothing else. The runtime is a child of the runner, started with
    its own session and watching the runner's standard input: when the runner dies the pipe ends, and the runtime
    ends with it. That the runtime ends by itself, and not by a hand of the test, is the rule this step proves.
    On Linux the sandbox ends it with the runner as well, so there the step holds with either of the two.
    """
    before = site.runner.connections()
    runtime = site.runtime_pid
    assert runtime is not None, "the test never saw the workspace's runtime"
    os.kill(site.runner.process.pid, signal.SIGKILL)
    await until(lambda: site.runner.process.ended(), 10.0, "the runner to end")
    await until(lambda: not alive(runtime), 30.0, "the runtime to end by itself with its runner")
    site.runtime_pid = None
    site.runner.process.start()
    await until(lambda: site.runner.connections() > before, 60.0, "the runner to connect again")
    await until(lambda: _answers(site), 30.0, "the workspace to answer again")
    assert await site.read("kept.txt") == b"written through primer\n"
    assert (await site.command("echo after the kill"))["stdout"] == "after the kill\n"
    _note_runtime_pid(site)


async def _primer_restart(site: LocalSite) -> None:
    before = site.runner.connections()
    old_runtime = site.runtime_pid
    await site.primer.process.stop()
    await site.primer.start()
    await until(lambda: site.runner.connections() > before, 60.0, "the runner to connect again")
    await until(lambda: _answers(site), 30.0, "the workspace to answer again")
    assert (await site.command("echo after primer"))["stdout"] == "after primer\n"
    # A primer restart does not touch the runner or its runtimes: the same runtime is still the runner's child.
    _note_runtime_pid(site)
    if old_runtime is not None:
        assert site.runtime_pid == old_runtime, (
            f"the runtime changed over a primer restart: {old_runtime} -> {site.runtime_pid}"
        )


async def _delete(site: LocalSite) -> None:
    pid = site.runtime_pid
    assert pid is not None and alive(pid), "the workspace had no runtime of its own to end"
    await site.call("DELETE", f"/v1/workspaces/{_WORKSPACE}")
    record = site.runner.folder / "workspaces.json"
    await until(lambda: json.loads(record.read_text()) == [], 20.0, "the runner to forget the workspace")
    assert not (site.runner.folder / "workspaces" / _WORKSPACE).exists(), (
        "the workspace's folder is still on the machine"
    )
    assert not (site.runner.folder / "local" / f"{_WORKSPACE}.json").exists(), "the record note is still on the machine"
    await until(lambda: not alive(pid), 20.0, "the workspace's runtime to end")
    site.runtime_pid = None


def _note_runtime_pid(site: LocalSite, *, changed: bool = False) -> None:
    """The workspace's runtime is the runner's one child once a command has run: take its pid by ``pgrep -P``.

    ``changed`` asserts the new runtime is a different process from the one noted before: after a restart the old
    runtime is gone and a new one took its place, so the pid cannot be the same.
    """
    if site.runner.process.ended():
        return
    before = site.runtime_pid
    out = subprocess.run(["pgrep", "-P", str(site.runner.process.pid)], capture_output=True, text=True).stdout
    children = [int(line) for line in out.split()]
    assert len(children) == 1, f"the runner has {len(children)} children, expected the one runtime: {children}"
    site.runtime_pid = children[0]
    if changed:
        assert before is None or children[0] != before, f"the runtime kept its pid across a restart: {children[0]}"


@pytest.mark.timeout(240)
async def test_a_joined_machines_local_workspace(local_site: LocalSite) -> None:
    site = local_site
    for step in (
        _join, _create, _files_and_commands, _sandbox_is_on, _terminal, _watch_reaches,
        _runner_restart, _runner_killed, _primer_restart, _delete,
    ):
        await _timed(site, step)
    _check_secrets(site, invisible={"runtime token"})
    print("seconds: " + ", ".join(f"{name} {seconds:.1f}" for name, seconds in site.took))