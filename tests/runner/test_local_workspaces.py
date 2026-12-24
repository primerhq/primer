"""Local workspaces on a machine, with real runtime processes (spec 5.7).

Every rule that closes something has its control: the same read or connection works for whoever may make it.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateParams
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.runner import local_runtime
from primer.runner.kinds import local
from primer.runner.policy import KindUnavailable, PolicyRefusal
from primer.runner.settings import LocalPolicy, RunnerSettings
from primer.runner.workspaces import MachineWorkspaces
from primer.workspace.local import confine
from primer.workspace.runtime.runtime_client import RuntimeClient

pytestmark = pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="macOS and Linux only")

SECRET = "made-up-runner-key"
PYTHON = shlex.quote(sys.executable)


class _Machine:
    """A runner's folder with a key in it, and its workspaces below it."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.folder = base / "runner"
        self.folder.mkdir()
        (self.folder / "identity.json").write_text(SECRET)
        self.root = base / "workspaces"  # beside the runner's folder, so that each is hidden by its own rule
        self.open: list[MachineWorkspaces] = []

    def workspaces(self, *, primer_url: str = "https://primer.example.com", **local_policy: bool) -> MachineWorkspaces:
        settings = RunnerSettings(
            primer_url=primer_url, root=self.root, max_workspaces=5, local=LocalPolicy(**local_policy)
        )
        made = MachineWorkspaces(settings, self.folder)
        self.open.append(made)
        return made


@pytest.fixture
async def machine() -> AsyncIterator[_Machine]:
    base = Path(tempfile.mkdtemp(prefix="psk-l-", dir="/var/tmp")).resolve()
    made = _Machine(base)
    try:
        yield made
    finally:
        for workspaces in made.open:
            await workspaces.aclose()
        if made.root.is_dir():
            for folder in made.root.iterdir():
                if folder.is_dir():
                    confine.discard_workspace_temp(folder)
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def needs_sandbox(machine: _Machine) -> None:
    if machine.workspaces().sandbox() == "unavailable":
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")


def _params(workspace_id: str, *, privileged: bool = False, **more: object) -> CreateParams:
    template = WorkspaceTemplate(
        id="t-1", provider_id="remote-1", description="test", backend=LocalTemplateConfig(privileged=privileged)
    )
    return CreateParams(workspace_id=workspace_id, template=template, **more)


@contextlib.asynccontextmanager
async def _client(
    workspaces: MachineWorkspaces, workspace_id: str, env: dict[str, str] | None = None
) -> AsyncIterator[RuntimeClient]:
    url, token = await workspaces.runtime(workspace_id, env or {})
    client = RuntimeClient(url=url, token=token)
    await client.connect()
    try:
        yield client
    finally:
        await client.aclose()


async def _run(client: RuntimeClient, command: str) -> str:
    done = await client.exec(command, timeout_s=60)
    return f"{done.exit_code}|{done.stdout}{done.stderr}"


def _port(url: str) -> int:
    return int(url.rstrip("/").rsplit(":", 1)[1])


def _listens(port: int) -> bool:
    with contextlib.suppress(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    return False


async def _until(condition) -> None:
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.05)


def _gone(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return state == "" or state.startswith("Z")


async def _still(path: Path) -> bool:
    """Whether nothing writes to *path* any more. The loop watched beats every 0.1 s and has been seen 0.4 s late on
    a loaded machine, so a short look would take a late loop for a stopped one."""
    before = path.stat().st_size
    await asyncio.sleep(2)
    return path.stat().st_size == before


def _leaves(marker: str) -> str:
    """A shell line that leaves a program running behind it, one that *marker* finds among this host's processes."""
    return f"sh -c 'while :; do sleep 0.1; done; : {marker}' >/dev/null 2>&1 &"


def _left(marker: str) -> list[int]:
    found = subprocess.run(["pgrep", "-f", f"done; : {marker}"], capture_output=True, text=True).stdout
    return [int(pid) for pid in found.split()]


def _kill(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def _runtime_pid(workspaces: MachineWorkspaces, workspace_id: str) -> int:
    return workspaces._drivers["local"]._running[workspace_id].process.pid


# -- what a workspace can do ------------------------------------------------


async def test_two_workspaces_run_files_commands_terminals_and_a_watch(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    for name in ("ws-a", "ws-b"):
        made = await workspaces.create(_params(name))
        assert made.workspace_root == str(machine.root / name)
        assert (machine.root / name).stat().st_mode & 0o777 == 0o700

    async with _client(workspaces, "ws-a") as a, _client(workspaces, "ws-b") as b:
        for client, name in ((a, "ws-a"), (b, "ws-b")):
            root = machine.root / name
            await client.write_file(str(root / "made.txt"), name.encode())
            assert await _run(client, "cat made.txt && git init -q g && echo git-ran") == f"0|{name}git-ran\n"

        watch = a.watch([str(machine.root / "ws-a")], ["create", "modify"])
        first = asyncio.ensure_future(anext(watch))
        await asyncio.sleep(1.0)  # the poller's first walk, so that the write is a change
        await a.write_file(str(machine.root / "ws-a" / "watched.txt"), b"1")
        async with asyncio.timeout(20):
            change = await first
            while not change.path.endswith("/watched.txt"):  # the write's temporary name may be seen first
                change = await anext(watch)
        await watch.aclose()

        terminal = await a.open_pty(cmd=["/bin/sh", "-c", "tty >/dev/null && echo terminal-ran"])
        text = b""
        async with asyncio.timeout(30):
            async for frame in terminal.events():
                text += frame.data
        assert b"terminal-ran" in text, text


async def test_a_command_reaches_no_other_workspace_and_not_the_runners_folder(
    machine: _Machine, needs_sandbox, monkeypatch
) -> None:
    # As if the machine's folders were outside every temp folder: then only hiding them closes them.
    monkeypatch.setattr(confine, "_shared_temp_folders", lambda: [])
    workspaces = machine.workspaces()
    for name in ("ws-a", "ws-b"):
        await workspaces.create(_params(name))
    (machine.root / "ws-b" / "secret.txt").write_text(SECRET)
    (machine.root / "ws-a" / "to-b").symlink_to(machine.root / "ws-b" / "secret.txt")
    (machine.root / "ws-a" / "to-key").symlink_to(machine.folder / "identity.json")
    other, key = machine.root / "ws-b" / "secret.txt", machine.folder / "identity.json"
    assert other.read_text() == SECRET and key.read_text() == SECRET

    async with _client(workspaces, "ws-a") as a:
        out = await _run(a, f"cat {other} {key} to-b to-key; ls {machine.root} {machine.folder}")

    assert SECRET not in out, out
    entries = set(out.split())  # a refusal names the path asked for; a listing names the entries
    assert not entries & {"ws-b", "secret.txt", "identity.json", "local", "workspaces.json"}, out


async def test_a_command_shares_no_temp_folder(machine: _Machine, needs_sandbox) -> None:
    other = machine.base / "other-programs.txt"
    other.write_text(SECRET)
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))

    async with _client(workspaces, "ws-a") as a:
        out = await _run(a, f'cat {other}; echo mine > "$TMPDIR/f" && cat "$TMPDIR/f"')

    assert SECRET not in out and "mine" in out, out


async def test_nothing_in_the_workspace_takes_the_runtimes_place(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    root = machine.root / "ws-a"
    (root / "aiohttp").mkdir()
    (root / "aiohttp" / "__init__.py").write_text("raise SystemExit(7)")

    async with _client(workspaces, "ws-a", {"PYTHONPATH": str(root)}) as a:
        assert await _run(a, "echo real") == "0|real\n"


async def test_the_runtime_loads_nothing_from_the_workspaces_user_site(
    machine: _Machine, needs_sandbox, monkeypatch
) -> None:
    """A runtime's HOME is inside its workspace, so what a command puts in the user site below it must not run as
    the runtime at its next start. Outside a virtual environment Python looks there by itself."""
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    driver = workspaces._drivers["local"]
    root = machine.root / "ws-a"
    # A runner that is not installed in a virtual environment.
    monkeypatch.setattr(local.sys, "executable", str(Path(sys.base_prefix) / "bin" / "python3"))

    def confined(argv: list[str]) -> str:
        """Run *argv* as the runtime is run: same sandbox, same environment."""
        command, env = driver._command(
            1, folder=root, state_path=".state", env={}, privileged=False, deadline=None
        )
        sandbox = command[: -len(driver._program())]
        done = subprocess.run(
            [*sandbox, *argv], cwd=root, env={**env, "PY": sys.executable}, capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    confined([
        "/bin/sh", "-c",
        'site="$("$PY" -E -P -c "import site; print(site.getusersitepackages())")" && mkdir -p "$site" && '
        "echo 'import builtins; builtins.PLANTED = True' > \"$site/usercustomize.py\"",
    ])
    probe = "import builtins; print(getattr(builtins, 'PLANTED', False))"
    program = driver._program()

    assert confined([sys.executable, "-E", "-P", "-c", probe]) == "True\n"  # the control: it is there to be loaded
    assert confined([*program[: program.index("-c")], "-c", probe]) == "False\n"


async def test_another_workspaces_runtime_asks_for_its_token(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    for name in ("ws-a", "ws-b"):
        await workspaces.create(_params(name))
    url, token = await workspaces.runtime("ws-b", {})
    async with _client(workspaces, "ws-b") as b:  # with its token it answers
        assert await _run(b, "echo mine") == "0|mine\n"

    ask = (
        "import urllib.request, urllib.error\n"
        f"try: urllib.request.urlopen('http://127.0.0.1:{_port(url)}/', timeout=10)\n"
        "except urllib.error.HTTPError as e: print('answered', e.code)\n"
    )
    async with _client(workspaces, "ws-a") as a:
        assert await _run(a, f"{PYTHON} -c {shlex.quote(ask)}") == "0|answered 401\n"
        seen = await _run(a, "ps eww -A 2>&1; cat /proc/*/environ /proc/*/cmdline 2>/dev/null")
    assert token not in seen, "the other workspace's token is readable"


async def test_the_token_is_in_no_argument_log_or_file(machine: _Machine, needs_sandbox, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    async with _client(workspaces, "ws-a") as a:
        await _run(a, "echo done")
    _, token = await workspaces.runtime("ws-a", {})

    arguments = subprocess.run(["ps", "eww", "-A"], capture_output=True, text=True).stdout
    on_disk = any(
        token.encode() in path.read_bytes() for path in machine.folder.rglob("*") if path.is_file()
    )

    assert token not in arguments, "in a process listing"
    assert token not in caplog.text, "in a log"
    assert not on_disk, "in a file"
    assert len(token) >= 43  # 256 bits


async def test_the_templates_values_reach_commands_and_do_not_move_the_runtime(
    machine: _Machine, needs_sandbox
) -> None:
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a", subprocess_timeout_seconds=123))
    env = {"MADE_UP": "value", "RUNTIME_HOST": "0.0.0.0", "RUNTIME_PORT": "1", "WORKSPACE_ROOT": "/elsewhere"}

    url, _ = await workspaces.runtime("ws-a", env)
    async with _client(workspaces, "ws-a") as a:
        out = await _run(a, 'echo "$MADE_UP $WORKSPACE_ROOT $PRIMER_SUBPROCESS_TIMEOUT_SECONDS $HOME"')

    root = machine.root / "ws-a"
    assert url.startswith("ws://127.0.0.1:") and _port(url) != 1
    assert out == f"0|value {root} 123 {root}/.tmp/home\n"


async def test_a_command_does_not_reach_primer_on_the_same_machine(machine: _Machine, needs_sandbox) -> None:
    if sys.platform != "darwin":
        pytest.skip("bwrap shares the network and cannot filter ports")
    with socket.socket() as primer, socket.socket() as other:
        for server in (primer, other):
            server.bind(("127.0.0.1", 0))
            server.listen(8)
        workspaces = machine.workspaces(primer_url=f"http://127.0.0.1:{primer.getsockname()[1]}")
        await workspaces.create(_params("ws-a"))
        connect = f"{PYTHON} -c \"import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 5)\""

        async with _client(workspaces, "ws-a") as a:
            assert (await _run(a, f"{connect} {other.getsockname()[1]}")).startswith("0|")
            assert not (await _run(a, f"{connect} {primer.getsockname()[1]}")).startswith("0|")


# -- restarts, deaths and deletes -------------------------------------------


async def test_a_stopped_runner_starts_the_runtime_again_with_a_new_token(machine: _Machine, needs_sandbox) -> None:
    first = machine.workspaces()
    await first.create(_params("ws-a", subprocess_timeout_seconds=123))
    url, token = await first.runtime("ws-a", {})
    async with _client(first, "ws-a") as a:
        assert await _run(a, "echo kept > kept.txt && echo ok") == "0|ok\n"
    await first.aclose()
    assert not _listens(_port(url))

    second = machine.workspaces()
    _, new_token = await second.runtime("ws-a", {})
    async with _client(second, "ws-a") as a:
        assert await _run(a, "cat kept.txt; echo $PRIMER_SUBPROCESS_TIMEOUT_SECONDS") == "0|kept\n123\n"
    assert new_token != token


_RUNNER = """
import asyncio, sys
from pathlib import Path
from primer.runner.settings import LocalPolicy, RunnerSettings
from primer.runner.workspaces import MachineWorkspaces
from tests.runner.test_local_workspaces import _leaves, _params
from primer.workspace.runtime.runtime_client import RuntimeClient

async def main():
    folder, root, privileged = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[4] == "privileged"
    settings = RunnerSettings(
        primer_url="https://primer.example.com", root=root, local=LocalPolicy(allow_privileged=privileged)
    )
    workspaces = MachineWorkspaces(settings, folder)
    await workspaces.create(_params("ws-a", privileged=privileged))
    url, token = await workspaces.runtime("ws-a", {})
    client = RuntimeClient(url=url, token=token)
    await client.connect()
    await client.exec(_leaves(sys.argv[3]), timeout_s=60)
    running = asyncio.ensure_future(client.exec("while :; do echo . >> beat.txt; sleep 0.1; done", timeout_s=120))
    beat = root / "ws-a" / "beat.txt"
    while not (beat.exists() and beat.stat().st_size):
        await asyncio.sleep(0.05)
    print(url, flush=True)
    await running

asyncio.run(main())
"""


@pytest.mark.parametrize("kind", ["sandboxed", "privileged"])
async def test_a_killed_runner_leaves_nothing_running(machine: _Machine, needs_sandbox, kind: str) -> None:
    marker = f"left-{uuid.uuid4().hex}"
    runner = subprocess.Popen(
        [sys.executable, "-c", _RUNNER, str(machine.folder), str(machine.root), marker, kind],
        stdout=subprocess.PIPE, text=True,
        cwd=Path(__file__).parents[2], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        url = (await asyncio.wait_for(asyncio.to_thread(runner.stdout.readline), 60)).strip()
        assert url.startswith("ws://"), "the runner did not get as far as a running command"
        beat = machine.root / "ws-a" / "beat.txt"  # a command's process id is its own on Linux: watch what it does
        assert _listens(_port(url))
        size = beat.stat().st_size
        await _until(lambda: beat.stat().st_size > size)  # the command runs: a loaded machine may take its time
        assert _left(marker), "a finished command's program runs on while the workspace does"

        runner.send_signal(signal.SIGKILL)

        await _until(lambda: not _listens(_port(url)))
        async with asyncio.timeout(20):
            while not await _still(beat):
                pass
        await _until(lambda: not _left(marker))
    finally:
        runner.kill()
        runner.wait(timeout=10)
        _kill(_left(marker))


@pytest.mark.parametrize("kind", ["sandboxed", "privileged"])
async def test_destroy_ends_what_a_finished_command_left_running(machine: _Machine, needs_sandbox, kind: str) -> None:
    marker = f"left-{uuid.uuid4().hex}"
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a", privileged=kind == "privileged"))
    try:
        async with _client(workspaces, "ws-a") as a:
            await _run(a, _leaves(marker))
            await _run(a, "true")
            assert _left(marker), "a finished command's program runs on while the workspace does"

        await workspaces.destroy("ws-a")

        await _until(lambda: not _left(marker))
    finally:
        _kill(_left(marker))


_ENDS_WHEN_TOLD = """
import subprocess, sys
sys.stdin.readline()
child = subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open(sys.argv[2], "w").write(str(child.pid))
print(f"Running on http://127.0.0.1:{sys.argv[1]} ", flush=True)
sys.stdin.readline()
"""


async def test_a_runtime_that_ends_by_itself_has_its_group_ended_then_and_never_signalled_again(
    tmp_path: Path, monkeypatch
) -> None:
    pidfile = tmp_path / "child.pid"
    running = await local_runtime.start_runtime(
        lambda port: ([sys.executable, "-c", _ENDS_WHEN_TOLD, str(port), str(pidfile)], dict(os.environ)), cwd=tmp_path
    )
    child = int(pidfile.read_text())
    try:
        assert not _gone(child)
        running.process.stdin.write(b"end\n")
        await running.process.stdin.drain()

        await _until(lambda: _gone(child))
        await asyncio.wait_for(running.drain, 10)
        sent: list[tuple[int, int]] = []
        monkeypatch.setattr(local_runtime.os, "killpg", lambda *call: sent.append(call))
        await local_runtime.stop_runtime(running)
        assert sent == []
    finally:
        _kill([child])


async def test_a_runtime_that_ended_is_started_again(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    await workspaces.runtime("ws-a", {})
    pid = _runtime_pid(workspaces, "ws-a")
    os.killpg(pid, signal.SIGKILL)
    await _until(lambda: _gone(pid))
    await _until(lambda: workspaces._drivers["local"]._running["ws-a"].process.returncode is not None)

    async with _client(workspaces, "ws-a") as a:
        assert await _run(a, "echo again") == "0|again\n"
    assert _runtime_pid(workspaces, "ws-a") != pid


async def test_primers_records_are_kept_in_the_workspace_also_after_a_restart(machine: _Machine, needs_sandbox) -> None:
    """The runtime keeps them with git, inside the sandbox: a session cannot start without that."""
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    async with _client(workspaces, "ws-a") as a:
        await a.state_commit(files={"one.txt": b"1"}, deletes=[], message="first")
    pid = _runtime_pid(workspaces, "ws-a")
    os.killpg(pid, signal.SIGKILL)
    await _until(lambda: _gone(pid))
    await _until(lambda: workspaces._drivers["local"]._running["ws-a"].process.returncode is not None)

    async with _client(workspaces, "ws-a") as a:
        await a.state_commit(files={"two.txt": b"2"}, deletes=[], message="second")
        assert await a.state_read(["one.txt", "two.txt"]) == {"one.txt": b"1", "two.txt": b"2"}


async def test_a_folder_deleted_by_hand_is_not_found(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    await workspaces.runtime("ws-a", {})
    shutil.rmtree(machine.root / "ws-a")

    with pytest.raises(NotFoundError):
        await workspaces.runtime("ws-a", {})
    await workspaces.destroy("ws-a")
    assert workspaces.ids() == []


async def test_a_repeated_create_keeps_the_files(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    first = await workspaces.create(_params("ws-a"))
    (machine.root / "ws-a" / "kept.txt").write_text("kept")

    assert await workspaces.create(_params("ws-a")) == first
    assert (machine.root / "ws-a" / "kept.txt").read_text() == "kept"


async def test_twenty_creates_at_once_fill_the_five_places(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()

    results = await asyncio.gather(
        *(workspaces.create(_params(f"ws-{n}")) for n in range(20)), return_exceptions=True
    )

    refused = [r for r in results if isinstance(r, PolicyRefusal)]
    assert len(refused) == 15 and len(workspaces.ids()) == 5
    assert sorted(path.name for path in machine.root.iterdir()) == workspaces.ids()


async def test_destroy_stops_the_runtime_and_removes_that_workspace_only(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    for name in ("ws-a", "ws-b"):
        await workspaces.create(_params(name))
    outside = machine.base / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("stays")
    url, _ = await workspaces.runtime("ws-a", {})
    async with _client(workspaces, "ws-a") as a:
        # A folder that may not be written to, as some package caches are, and a link out of the workspace.
        made = await _run(a, "mkdir -p ro/in && echo x > ro/in/f && chmod -R a-w ro && echo made")
        assert made == "0|made\n"
    (machine.root / "ws-a" / "out").symlink_to(outside)
    temps = confine.workspace_temp_paths(machine.root / "ws-a")

    await workspaces.destroy("ws-a")

    assert not (machine.root / "ws-a").exists()
    assert (outside / "file.txt").read_text() == "stays"
    assert outside.stat().st_mode & 0o777 != 0
    assert not _listens(_port(url))
    assert [path for path in temps if path.exists() or path.is_symlink()] == []
    assert sorted(path.name for path in machine.root.iterdir()) == ["ws-b"]
    assert sorted(path.name for path in (machine.folder / "local").iterdir()) == ["ws-b.json"]
    assert workspaces.ids() == ["ws-b"]


async def test_destroy_of_a_workspace_replaced_by_a_link_removes_the_link_only(
    machine: _Machine, needs_sandbox
) -> None:
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    outside = machine.base / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("stays")
    shutil.rmtree(machine.root / "ws-a")
    (machine.root / "ws-a").symlink_to(outside)

    for call in (workspaces.runtime("ws-a", {}), workspaces.create(_params("ws-a"))):
        with pytest.raises(ConfigError):
            await call
    await workspaces.destroy("ws-a")

    assert not os.path.lexists(machine.root / "ws-a")
    assert (outside / "file.txt").read_text() == "stays"


@pytest.mark.skipif(
    os.chmod not in os.supports_follow_symlinks, reason="chmod follows links here; no sandboxed process is left to swap one"
)
def test_giving_rights_back_follows_no_link_swapped_in_after_the_look(tmp_path: Path, monkeypatch) -> None:
    outside = tmp_path / "outside"
    outside.write_text("stays")
    outside.chmod(0o600)
    folder = tmp_path / "top" / "d"
    folder.mkdir(parents=True)
    folder.chmod(0o077)
    look = os.stat

    def swapped_after_the_look(path, *args, **kwargs):
        seen = look(path, *args, **kwargs)
        if path == "d" and "dir_fd" in kwargs:  # what a process still writing the workspace can do here
            folder.rmdir()
            folder.symlink_to(outside)
        return seen

    monkeypatch.setattr(local.os, "stat", swapped_after_the_look)
    local._allow_removal(tmp_path / "top")

    assert folder.is_symlink()
    assert look(outside).st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.chmod not in os.supports_follow_symlinks, reason="chmod follows links here")
def test_giving_rights_back_to_a_folder_that_is_a_link_changes_nothing_behind_it(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o500)
    (tmp_path / "top").symlink_to(outside)

    local._allow_removal(tmp_path / "top")

    assert outside.stat().st_mode & 0o777 == 0o500


async def test_a_changed_root_folder_keeps_the_record_until_it_is_set_back(
    machine: _Machine, needs_sandbox
) -> None:
    first = machine.workspaces()
    await first.create(_params("ws-a"))
    await first.aclose()
    old, machine.root = machine.root, machine.base / "elsewhere"
    moved = machine.workspaces()

    for call in (moved.create(_params("ws-a")), moved.runtime("ws-a", {}), moved.destroy("ws-a")):
        with pytest.raises(ConfigError, match=r"made elsewhere.*\(root\)") as excinfo:
            await call
        assert str(old) not in str(excinfo.value) and str(machine.root) not in str(excinfo.value)
    assert moved.ids() == ["ws-a"] and (old / "ws-a").is_dir()

    machine.root = old
    back = machine.workspaces()
    await back.destroy("ws-a")
    assert back.ids() == [] and not (old / "ws-a").exists()


# -- what the machine refuses -----------------------------------------------


async def test_a_folder_the_runner_did_not_make_is_refused_and_kept(machine: _Machine, needs_sandbox) -> None:
    workspaces = machine.workspaces()
    (machine.root / "ws-a").mkdir()
    (machine.root / "ws-a" / "theirs.txt").write_text("theirs")

    with pytest.raises(PolicyRefusal, match="already taken"):
        await workspaces.create(_params("ws-a"))
    await workspaces.destroy("ws-a")

    assert (machine.root / "ws-a" / "theirs.txt").read_text() == "theirs"


async def test_a_workspaces_folder_others_can_write_is_refused(machine: _Machine) -> None:
    machine.root.mkdir()
    machine.root.chmod(0o770)
    workspaces = machine.workspaces()

    kinds = {kind.kind: kind for kind in await workspaces.kinds()}
    assert not kinds["local"].available and "(root)" in kinds["local"].reason
    with pytest.raises(PolicyRefusal, match=r"\(root\)"):
        await workspaces.create(_params("ws-a"))


async def test_a_privileged_workspace_runs_unsandboxed_only_while_the_owner_allows_it(machine: _Machine) -> None:
    with pytest.raises(PolicyRefusal, match=r"\(local\.allow_privileged\)"):
        await machine.workspaces().create(_params("ws-a", privileged=True))

    allowing = machine.workspaces(allow_privileged=True)
    await allowing.create(_params("ws-a", privileged=True))
    async with _client(allowing, "ws-a") as a:
        assert await _run(a, f"cat {machine.folder}/identity.json") == f"0|{SECRET}"
    await allowing.aclose()

    with pytest.raises(PolicyRefusal, match=r"\(local\.allow_privileged\)"):
        await machine.workspaces().runtime("ws-a", {})


async def test_a_switched_off_kind_does_not_start_its_workspaces_and_can_delete_them(
    machine: _Machine, needs_sandbox
) -> None:
    first = machine.workspaces()
    await first.create(_params("ws-a"))
    await first.aclose()
    off = machine.workspaces(enabled=False)

    with pytest.raises(PolicyRefusal, match=r"\(local\.enabled\)"):
        await off.runtime("ws-a", {})
    await off.destroy("ws-a")

    assert not (machine.root / "ws-a").exists()


def _without_a_sandbox(monkeypatch) -> None:
    real = local.build_policy
    monkeypatch.setattr(
        local, "build_policy",
        lambda config: dataclasses.replace(real(config), level=confine.ExecIsolation.UNAVAILABLE),
    )


async def test_without_a_sandbox_nothing_runs_that_should_be_sandboxed(machine: _Machine, monkeypatch) -> None:
    if machine.workspaces().sandbox() != "unavailable":
        await machine.workspaces().create(_params("ws-old"))
    _without_a_sandbox(monkeypatch)

    plain = machine.workspaces()
    kinds = {kind.kind: kind for kind in await plain.kinds()}
    assert plain.sandbox() == "unavailable"
    assert not kinds["local"].available and kinds["local"].reason == local._NO_SANDBOX
    with pytest.raises(PolicyRefusal, match="sandbox"):
        await plain.create(_params("ws-a"))
    if "ws-old" in plain.ids():
        with pytest.raises(PolicyRefusal, match="sandbox"):
            await plain.runtime("ws-old", {})

    allowing = machine.workspaces(allow_privileged=True)
    kinds = {kind.kind: kind for kind in await allowing.kinds()}
    assert kinds["local"].available and kinds["local"].reason == "privileged templates only"
    assert allowing.sandbox() == "unavailable"
    with pytest.raises(PolicyRefusal, match="sandbox"):
        await allowing.create(_params("ws-b"))
    await allowing.create(_params("ws-c", privileged=True))


async def test_a_machine_with_a_sandbox_limits_nothing(machine: _Machine, needs_sandbox) -> None:
    kinds = {kind.kind: kind for kind in await machine.workspaces(allow_privileged=True).kinds()}

    assert kinds["local"].available and kinds["local"].reason is None


async def test_a_sandbox_that_does_not_start_counts_as_none(machine: _Machine, monkeypatch) -> None:
    """Tried with a real command, not only looked up: a sandbox program that fails means no sandbox."""
    monkeypatch.setattr(local, "confine", lambda *args, **kwargs: [sys.executable, "-c", "raise SystemExit(1)"])

    assert machine.workspaces().sandbox() == "unavailable"


async def test_a_sandbox_that_cannot_be_set_up_names_none_of_the_machines_paths(
    machine: _Machine, needs_sandbox, monkeypatch, caplog
) -> None:
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))

    def refuse(*args: object, **kwargs: object) -> list[str]:
        raise confine.ExecUnavailable(f"{machine.folder} is not a private folder of the runner's user")

    monkeypatch.setattr(local, "confine", refuse)
    with pytest.raises(ConfigError) as refused:
        await workspaces.runtime("ws-a", {})

    assert "sandbox" in str(refused.value) and str(machine.base) not in str(refused.value)
    assert str(machine.folder) in caplog.text  # the owner's log keeps the reason


async def test_a_machine_without_the_runtime_package_says_so_and_still_runs(machine: _Machine, monkeypatch) -> None:
    monkeypatch.setattr(local, "_runtime_packages", lambda: None)
    workspaces = machine.workspaces(allow_privileged=True)

    kinds = {kind.kind: kind for kind in await workspaces.kinds()}

    assert not kinds["local"].available and "primer-runtime" in kinds["local"].reason
    with pytest.raises(PolicyRefusal, match="primer-runtime"):
        await workspaces.create(_params("ws-a", privileged=True))
    assert workspaces.ids() == []


async def test_a_runtime_package_that_does_not_import_counts_as_missing(machine: _Machine, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "primer_runtime.server", None)  # found on disk, and importing it fails

    kinds = {kind.kind: kind for kind in await machine.workspaces().kinds()}

    assert not kinds["local"].available and "primer-runtime" in kinds["local"].reason


# -- starting and stopping a runtime ----------------------------------------


def _program(monkeypatch, script: str) -> None:
    monkeypatch.setattr(local.LocalKindDriver, "_program", lambda self: ["/bin/sh", "-c", script])


async def test_a_runtime_that_never_listens_is_stopped_and_said(machine: _Machine, monkeypatch) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a", privileged=True))
    started = machine.base / "started"
    _program(monkeypatch, f"echo $$ >> {started}; exec sleep 60")
    monkeypatch.setattr(local_runtime, "START_WAIT_S", 0.5)

    with pytest.raises(ConfigError, match="did not start"):
        await workspaces.runtime("ws-a", {})

    pids = [int(line) for line in started.read_text().split()]
    assert len(pids) == 2  # a second port is tried once
    await _until(lambda: all(_gone(pid) for pid in pids))


async def test_a_taken_port_is_followed_by_another(machine: _Machine, needs_sandbox, monkeypatch) -> None:
    workspaces = machine.workspaces()
    await workspaces.create(_params("ws-a"))
    real = local_runtime.free_port
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(8)
        ports = [taken.getsockname()[1]]
        monkeypatch.setattr(local_runtime, "free_port", lambda: ports.pop() if ports else real())

        url, _ = await workspaces.runtime("ws-a", {})

        assert _port(url) != taken.getsockname()[1]
    async with _client(workspaces, "ws-a") as a:
        assert await _run(a, "echo ok") == "0|ok\n"


async def test_a_runtime_that_ignores_the_first_signal_is_killed(machine: _Machine, monkeypatch) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a", privileged=True))
    _program(monkeypatch, 'trap "" TERM; echo "Running on http://127.0.0.1:$RUNTIME_PORT ="; while :; do sleep 1; done')
    monkeypatch.setattr(local_runtime, "STOP_WAIT_S", 0.5)
    await workspaces.runtime("ws-a", {})
    pid = _runtime_pid(workspaces, "ws-a")

    async with asyncio.timeout(10):
        await workspaces.aclose()

    await _until(lambda: _gone(pid))


async def _starting(machine: _Machine, monkeypatch, script: str) -> tuple[MachineWorkspaces, Path]:
    """A privileged workspace whose "runtime" is *script*, after it wrote its process id to the returned file."""
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a", privileged=True))
    started = machine.base / "started"
    _program(monkeypatch, f"echo $$ > {started}.new && mv {started}.new {started}; {script}")
    return workspaces, started


async def test_nothing_is_started_once_the_runner_is_stopping(machine: _Machine, monkeypatch) -> None:
    workspaces, started = await _starting(machine, monkeypatch, "exec sleep 60")
    await workspaces.aclose()

    with pytest.raises(KindUnavailable):
        await workspaces.runtime("ws-a", {})

    assert not started.exists()


async def test_a_runtime_that_comes_up_while_the_runner_stops_is_stopped(machine: _Machine, monkeypatch) -> None:
    go = machine.base / "go"
    ready = 'echo "Running on http://127.0.0.1:$RUNTIME_PORT ="; exec sleep 60'
    workspaces, started = await _starting(machine, monkeypatch, f"while [ ! -e {go} ]; do sleep 0.05; done; {ready}")
    starting = asyncio.ensure_future(workspaces.runtime("ws-a", {}))
    await _until(started.exists)

    await workspaces.aclose()
    go.touch()

    with pytest.raises(KindUnavailable):
        await starting
    await _until(lambda: _gone(int(started.read_text())))


async def test_a_start_that_is_cancelled_leaves_nothing_running(machine: _Machine, monkeypatch) -> None:
    workspaces, started = await _starting(machine, monkeypatch, "exec sleep 60")
    starting = asyncio.ensure_future(workspaces.runtime("ws-a", {}))
    await _until(started.exists)

    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting

    await _until(lambda: _gone(int(started.read_text())))
