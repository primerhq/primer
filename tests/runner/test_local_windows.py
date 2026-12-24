"""Local workspaces on Windows: privileged templates only, Git's sh, and no Unix call.

On another system the runner is told it is on Windows (``policy.WINDOWS``), and only what Windows itself does (where
Git's sh is, a read-only file that cannot be removed, a file another program holds) is faked. On Windows all of it is
real.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateParams
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.runner import local_runtime, policy
from primer.runner.kinds import local
from primer.runner.policy import PolicyRefusal
from primer.runner.settings import LocalPolicy, RunnerSettings
from primer.runner.workspaces import MachineWorkspaces
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer_runtime import winjob
from primer_runtime.paths import to_wire

ON_WINDOWS = sys.platform == "win32"


class _Machine:
    """A user's folder (with a space and an accent, as Windows users have) holding the runner and its workspaces."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.folder = home / "runner"
        self.folder.mkdir()
        self.root = home / "workspaces"
        self.open: list[MachineWorkspaces] = []

    def workspaces(self, *, max_workspaces: int = 20, **local_policy: bool) -> MachineWorkspaces:
        settings = RunnerSettings(
            primer_url="https://primer.example.com", root=self.root, max_workspaces=max_workspaces,
            local=LocalPolicy(**local_policy),
        )
        made = MachineWorkspaces(settings, self.folder)
        self.open.append(made)
        return made


@pytest.fixture
async def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Machine]:
    home = tmp_path / "Jane Do\u00e9"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setattr(policy, "WINDOWS", True, raising=False)
    if not ON_WINDOWS:
        monkeypatch.setattr(winjob, "find_sh", lambda: "/bin/sh")
    made = _Machine(home)
    try:
        yield made
    finally:
        for workspaces in made.open:
            await workspaces.aclose()


def _params(workspace_id: str, *, privileged: bool = True) -> CreateParams:
    template = WorkspaceTemplate(
        id="t-1", provider_id="remote-1", description="test", backend=LocalTemplateConfig(privileged=privileged)
    )
    return CreateParams(workspace_id=workspace_id, template=template)


async def _local_kind(workspaces: MachineWorkspaces):
    return next(kind for kind in await workspaces.kinds() if kind.kind == "local")


# -- what the machine reports -----------------------------------------------


async def test_no_sandbox_is_built_or_tried(machine: _Machine, monkeypatch) -> None:
    """There is none on Windows. Building one would also ask which files can be executed, which there is every
    file."""

    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("a sandbox policy was built on Windows")

    monkeypatch.setattr(local, "build_policy", never)

    assert (await _local_kind(machine.workspaces(allow_privileged=True))).available


async def test_the_report_asks_for_privileged_workspaces(machine: _Machine) -> None:
    kind = await _local_kind(machine.workspaces())

    assert not kind.available
    assert "Windows" in kind.reason and "local.allow_privileged" in kind.reason
    assert "bubblewrap" not in kind.reason


async def test_the_report_says_privileged_templates_only(machine: _Machine) -> None:
    workspaces = machine.workspaces(allow_privileged=True)

    kind = await _local_kind(workspaces)

    assert (kind.available, kind.reason) == (True, "privileged templates only")
    assert workspaces.sandbox() == "unavailable"


async def test_the_report_names_git_for_windows_when_it_is_missing(machine: _Machine, monkeypatch) -> None:
    monkeypatch.setattr(winjob, "find_sh", lambda: None)

    kind = await _local_kind(machine.workspaces(allow_privileged=True))

    assert not kind.available and "https://gitforwindows.org" in kind.reason


def test_a_shell_that_runs_no_command_is_said(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(winjob, "find_sh", lambda: str(tmp_path / "no-such-sh"))

    assert "did not run a command" in local._shell_problem()


def test_a_shell_that_runs_a_command_is_no_problem(monkeypatch) -> None:
    if not ON_WINDOWS:
        monkeypatch.setattr(winjob, "find_sh", lambda: "/bin/sh")

    assert local._shell_problem() is None


async def test_a_sandboxed_template_is_refused_before_anything_is_made(machine: _Machine) -> None:
    workspaces = machine.workspaces(allow_privileged=True)

    with pytest.raises(PolicyRefusal, match="no sandbox on Windows: use a privileged template"):
        await workspaces.create(_params("ws-a", privileged=False))

    assert workspaces.ids() == [] and not (machine.root / "ws-a").exists()


async def test_a_workspace_that_is_not_known_to_be_privileged_is_not_started(machine: _Machine) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    (machine.folder / local._note("ws-a")).unlink()  # without its note a workspace counts as sandboxed

    with pytest.raises(PolicyRefusal, match="on Windows have no sandbox"):
        await workspaces.runtime("ws-a", {})


async def test_a_workspaces_folder_outside_the_user_folder_is_refused_and_not_made(
    machine: _Machine, tmp_path: Path
) -> None:
    machine.root = tmp_path / "outside" / "workspaces"

    kind = await _local_kind(machine.workspaces(allow_privileged=True))

    assert not kind.available and "user folder" in kind.reason and "(root)" in kind.reason
    assert not machine.root.exists()


# -- a workspace, start to end ------------------------------------------------


@contextlib.asynccontextmanager
async def _client(workspaces: MachineWorkspaces, workspace_id: str) -> AsyncIterator[RuntimeClient]:
    url, token = await workspaces.runtime(workspace_id, {})
    client = RuntimeClient(url=url, token=token)
    await client.connect()
    try:
        yield client
    finally:
        await client.aclose()


async def test_a_command_runs_in_the_workspace_and_destroy_removes_it(machine: _Machine) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    folder = machine.root / "ws-a"

    async with _client(workspaces, "ws-a") as client:
        assert client.workspace_root == to_wire(folder.resolve())
        done = await client.exec("echo hi > made.txt && cat made.txt", timeout_s=60)
        assert (done.exit_code, done.stdout) == (0, "hi\n")
    await workspaces.destroy("ws-a")

    assert not folder.exists() and workspaces.ids() == []


def _refuse_removal_of(monkeypatch: pytest.MonkeyPatch, refused) -> None:
    """Make ``os.unlink`` answer as Windows does for the files *refused* names."""
    # Windows has no calls relative to a folder descriptor, so rmtree walks by path there.
    monkeypatch.setattr(shutil, "_use_fd_functions", False)
    real = os.unlink

    def unlink(path, *, dir_fd=None) -> None:
        if refused(path, os.stat(path, dir_fd=dir_fd, follow_symlinks=False)):
            raise PermissionError(13, "Access is denied", path)
        real(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink)


async def test_destroy_removes_files_marked_read_only(machine: _Machine, monkeypatch) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    marked = machine.root / "ws-a" / "objects" / "ab12"  # as git leaves its objects
    marked.parent.mkdir()
    marked.write_text("x")
    marked.chmod(stat.S_IREAD)
    if not ON_WINDOWS:
        _refuse_removal_of(monkeypatch, lambda path, info: not info.st_mode & stat.S_IWRITE)

    await workspaces.destroy("ws-a")

    assert not (machine.root / "ws-a").exists()


@contextlib.contextmanager
def _held(monkeypatch: pytest.MonkeyPatch, path: Path) -> Iterator[None]:
    """Another program has *path* open, so that it cannot be deleted."""
    if ON_WINDOWS:
        with path.open("rb"):
            yield
        return
    with monkeypatch.context() as patch:
        _refuse_removal_of(patch, lambda asked, info: os.path.basename(asked) == path.name)
        yield


async def test_destroy_names_a_held_file_and_keeps_the_record(machine: _Machine, monkeypatch) -> None:
    monkeypatch.setattr(local, "_REMOVE_WAIT_S", 0.3, raising=False)
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    held = machine.root / "ws-a" / "logs" / "server.log"
    held.parent.mkdir()
    held.write_text("x")

    with _held(monkeypatch, held):
        with pytest.raises(ConfigError, match=r"logs[\\/]server\.log.*\(root\)"):
            await workspaces.destroy("ws-a")
        assert workspaces.ids() == ["ws-a"] and held.exists()

    await workspaces.destroy("ws-a")
    assert workspaces.ids() == [] and not (machine.root / "ws-a").exists()


async def test_destroy_waits_for_a_file_that_is_let_go(machine: _Machine, monkeypatch) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    held = machine.root / "ws-a" / "server.log"
    held.write_text("x")

    holding = _held(monkeypatch, held)
    holding.__enter__()
    asyncio.get_running_loop().call_later(0.4, holding.__exit__, None, None, None)
    await workspaces.destroy("ws-a")

    assert workspaces.ids() == [] and not (machine.root / "ws-a").exists()


def _link(target: Path, link: Path) -> None:
    """A folder link: a junction on Windows (no rights needed), a symlink elsewhere."""
    if ON_WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


async def test_destroy_changes_no_mode_through_a_link(machine: _Machine, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(local, "_REMOVE_WAIT_S", 0.3)
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    theirs.chmod(0o500)
    before = theirs.stat().st_mode
    _link(theirs, machine.root / "ws-a" / "link")
    changed: list[str] = []
    real_chmod = os.chmod

    def chmod(path, mode, **kwargs) -> None:
        changed.append(os.path.basename(path))
        real_chmod(path, mode, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "chmod", chmod)
        _refuse_removal_of(patch, lambda path, info: os.path.basename(path) == "link")
        with pytest.raises(ConfigError, match="link"):
            await workspaces.destroy("ws-a")

    assert changed == [] and theirs.stat().st_mode == before


@pytest.mark.parametrize("where", ["the folder itself", "inside the folder"])
async def test_destroy_removes_a_link_and_never_what_it_points_to(
    machine: _Machine, tmp_path: Path, where: str
) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.txt").write_text("theirs")
    folder = machine.root / "ws-a"
    if where == "the folder itself":
        folder.rmdir()
        _link(outside, folder)
    else:
        _link(outside, folder / "out")

    await workspaces.destroy("ws-a")

    assert not os.path.lexists(folder)
    assert (outside / "theirs.txt").read_text() == "theirs"


async def test_a_junction_in_the_workspaces_place_is_not_the_workspace(
    machine: _Machine, tmp_path: Path, monkeypatch
) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    folder = machine.root / "ws-a"
    if ON_WINDOWS:
        folder.rmdir()
        _link(tmp_path, folder)
    else:
        monkeypatch.setattr(os.path, "isjunction", lambda path: Path(path) == folder.resolve())

    with pytest.raises(ConfigError, match="no longer a folder"):
        await workspaces.runtime("ws-a", {})


# -- the machine at work, with real processes ---------------------------------


async def test_two_workspaces_at_once_have_files_commands_and_a_watch(machine: _Machine) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    for name in ("ws-a", "ws-b"):
        await workspaces.create(_params(name))

    async with _client(workspaces, "ws-a") as a, _client(workspaces, "ws-b") as b:
        for client, name in ((a, "ws-a"), (b, "ws-b")):
            await client.write_file(f"{client.workspace_root}/made.txt", name.encode())
        for client, name in ((a, "ws-a"), (b, "ws-b")):  # both are written: neither took the other's file
            assert await client.read_file(f"{client.workspace_root}/made.txt") == name.encode()
            done = await client.exec("cat made.txt", timeout_s=60)
            assert (done.exit_code, done.stdout) == (0, name)

        watch = a.watch([a.workspace_root], ["create", "modify"])
        first = asyncio.ensure_future(anext(watch))
        await asyncio.sleep(1.0)  # the watch is on before the write, so that the write is a change
        await a.write_file(f"{a.workspace_root}/watched.txt", b"1")
        async with asyncio.timeout(20):
            change = await first
            while not change.path.endswith("/watched.txt"):  # the write's temporary name may be seen first
                change = await anext(watch)
        await watch.aclose()


async def test_the_files_stay_when_the_runner_is_started_again(machine: _Machine) -> None:
    first = machine.workspaces(allow_privileged=True)
    await first.create(_params("ws-a"))
    async with _client(first, "ws-a") as a:
        await a.write_file(f"{a.workspace_root}/kept.txt", b"kept")
    _, token = await first.runtime("ws-a", {})
    await first.aclose()

    second = machine.workspaces(allow_privileged=True)
    async with _client(second, "ws-a") as a:
        assert await a.read_file(f"{a.workspace_root}/kept.txt") == b"kept"
    assert (await second.runtime("ws-a", {}))[1] != token


#: A loop that writes a beat to a file, and ends by itself after a minute.
_BEAT = "n=0; while [ $n -lt 600 ]; do echo . >> {}; sleep 0.1; n=$((n+1)); done"

#: The machine program in its own process, with a finished command's program left running and a command still running.
_RUNNER = """
import asyncio, sys
from pathlib import Path
from primer.runner import policy
from primer.runner.settings import LocalPolicy, RunnerSettings
from primer.runner.workspaces import MachineWorkspaces
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer_runtime import winjob
from tests.runner.test_local_windows import _BEAT, ON_WINDOWS, _params

async def main():
    if not ON_WINDOWS:
        policy.WINDOWS, winjob.find_sh = True, lambda: "/bin/sh"
    folder, root = Path(sys.argv[1]), Path(sys.argv[2])
    settings = RunnerSettings(
        primer_url="https://primer.example.com", root=root, local=LocalPolicy(allow_privileged=True)
    )
    workspaces = MachineWorkspaces(settings, folder)
    await workspaces.create(_params("ws-a"))
    url, token = await workspaces.runtime("ws-a", {})
    client = RuntimeClient(url=url, token=token)
    await client.connect()
    await client.exec(f"sh -c '{_BEAT.format('left.txt')}' >/dev/null 2>&1 &", timeout_s=60)
    running = asyncio.ensure_future(client.exec(_BEAT.format("beat.txt"), timeout_s=120))
    while not all((root / "ws-a" / name).exists() for name in ("beat.txt", "left.txt")):
        await asyncio.sleep(0.05)
    print(url, flush=True)
    await running

asyncio.run(main())
"""


def _listens(url: str) -> bool:
    with contextlib.suppress(OSError):
        socket.create_connection(("127.0.0.1", int(url.rstrip("/").rsplit(":", 1)[1])), timeout=1).close()
        return True
    return False


async def _still(path: Path) -> bool:
    """Whether nothing writes to *path* any more. The loop watched beats every 0.1 s and has been seen 0.4 s late on
    a loaded machine, so a short look would take a late loop for a stopped one."""
    before = path.stat().st_size
    await asyncio.sleep(2)
    return path.stat().st_size == before


async def test_a_killed_runner_leaves_nothing_running(machine: _Machine) -> None:
    beats = [machine.root / "ws-a" / name for name in ("beat.txt", "left.txt")]
    runner = subprocess.Popen(
        [sys.executable, "-c", _RUNNER, str(machine.folder), str(machine.root)],
        stdout=subprocess.PIPE, text=True,
        cwd=Path(__file__).parents[2], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        url = (await asyncio.wait_for(asyncio.to_thread(runner.stdout.readline), 60)).strip()
        assert url.startswith("ws://"), "the runner did not get as far as a running command"
        assert _listens(url)
        for beat in beats:  # the commands run: a loaded machine may take its time
            size = beat.stat().st_size
            async with asyncio.timeout(20):
                while beat.stat().st_size <= size:
                    await asyncio.sleep(0.05)

        runner.kill()

        async with asyncio.timeout(20):
            while _listens(url) or not all([await _still(beat) for beat in beats]):
                await asyncio.sleep(0.1)
    finally:
        runner.kill()
        runner.wait(timeout=10)


async def test_a_folder_deleted_by_hand_is_not_found(machine: _Machine) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))
    await workspaces.runtime("ws-a", {})
    if ON_WINDOWS:  # Windows keeps a folder that a running program works in: the runner is stopped first
        await workspaces.aclose()
        workspaces = machine.workspaces(allow_privileged=True)
    shutil.rmtree(machine.root / "ws-a")

    with pytest.raises(NotFoundError):
        await workspaces.runtime("ws-a", {})
    await workspaces.destroy("ws-a")

    assert workspaces.ids() == []


async def test_a_repeated_create_keeps_the_files(machine: _Machine) -> None:
    workspaces = machine.workspaces(allow_privileged=True)
    first = await workspaces.create(_params("ws-a"))
    (machine.root / "ws-a" / "kept.txt").write_text("kept")

    assert await workspaces.create(_params("ws-a")) == first
    assert (machine.root / "ws-a" / "kept.txt").read_text() == "kept"


async def test_twenty_creates_at_once_fill_the_five_places(machine: _Machine) -> None:
    workspaces = machine.workspaces(max_workspaces=5, allow_privileged=True)

    results = await asyncio.gather(
        *(workspaces.create(_params(f"ws-{n}")) for n in range(20)), return_exceptions=True
    )

    refused = [r for r in results if isinstance(r, PolicyRefusal)]
    assert len(refused) == 15 and len(workspaces.ids()) == 5
    assert sorted(path.name for path in machine.root.iterdir()) == workspaces.ids()


async def test_destroy_removes_a_cloned_repository(machine: _Machine, tmp_path: Path) -> None:
    source = tmp_path / "source"  # made here: no network
    source.mkdir()
    (source / "file.txt").write_text("x")
    commit = ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "one"]
    for args in (["init", "-q"], ["add", "."], commit):
        subprocess.run(["git", "-C", str(source), *args], check=True)
    workspaces = machine.workspaces(allow_privileged=True)
    await workspaces.create(_params("ws-a"))

    async with _client(workspaces, "ws-a") as a:
        clone = f"git clone -q --no-hardlinks {shlex.quote(to_wire(source))} repo && cat repo/file.txt"
        done = await a.exec(clone, timeout_s=60)
        assert (done.exit_code, done.stdout) == (0, "x"), done.stderr
    await workspaces.destroy("ws-a")

    assert not (machine.root / "ws-a").exists() and workspaces.ids() == []


# -- stopping a runtime -------------------------------------------------------

#: Listens (in words only), writes down how it was stopped.
_RUNTIME = r"""
import pathlib, signal, sys
mark, port = pathlib.Path(sys.argv[1]), sys.argv[2]
signal.signal(signal.SIGTERM, lambda *_: (mark.write_text("signalled"), sys.exit(0)))
sys.stdin.readline()
print(f"Running on http://127.0.0.1:{port} ", flush=True)
sys.stdin.read()
mark.write_text("pipe closed")
"""


async def _started(tmp_path: Path, script: str = _RUNTIME) -> local_runtime.RunningRuntime:
    mark = tmp_path / "mark"
    running = await local_runtime.start_runtime(
        lambda port: ([sys.executable, "-c", script, str(mark), str(port)], dict(os.environ)), cwd=tmp_path
    )
    assert running is not None
    return running


async def test_a_runtime_is_stopped_by_closing_its_input_and_no_signal(tmp_path: Path) -> None:
    running = await _started(tmp_path)

    await local_runtime.stop_runtime(running)

    assert running.process.returncode == 0
    assert (tmp_path / "mark").read_text() == "pipe closed"


async def test_a_runtime_that_stays_is_killed_after_the_wait(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(local_runtime, "STOP_WAIT_S", 0.5)
    deaf = "import sys, time\nsys.stdin.readline()\nprint(f'Running on http://127.0.0.1:{sys.argv[2]} ', flush=True)\n"
    running = await _started(tmp_path, deaf + "time.sleep(60)")

    before = asyncio.get_running_loop().time()
    await local_runtime.stop_runtime(running)

    assert running.process.returncode is not None
    assert asyncio.get_running_loop().time() - before >= 0.5


async def test_on_windows_no_process_group_is_signalled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(policy, "WINDOWS", True, raising=False)
    monkeypatch.delattr(os, "killpg", raising=False)  # Windows has none
    monkeypatch.setattr(local_runtime, "STOP_WAIT_S", 0.5)
    listens = (
        "import sys, time\nsys.stdin.readline()\n"
        "print(f'Running on http://127.0.0.1:{sys.argv[2]} ', flush=True)\n"
    )

    ends = await _started(tmp_path, listens)  # by itself: what reads its output then ends what is left
    await asyncio.wait_for(ends.drain, 10)
    for script in (_RUNTIME, listens + "time.sleep(60)"):
        running = await _started(tmp_path, script)
        await local_runtime.stop_runtime(running)

        assert running.process.returncode is not None
