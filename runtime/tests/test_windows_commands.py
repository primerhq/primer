"""Commands on Windows: Git's sh, arguments and environment as given, and a stop that takes everything with it."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator

import aiohttp
import pytest

from primer_runtime import ops, winjob
from primer_runtime.exec import run_exec
from primer_runtime.locks import WorkspaceLockTable
from primer_runtime.ops import OpError
from primer_runtime.paths import to_wire
from primer_runtime.protocol import PROTOCOL_VERSION, ErrorCode

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows behaviour")

# Leaves a program running behind a command that is over, and writes down its number.
LEAVE = "sleep 30 >/dev/null 2>&1 & sleep 1; cat /proc/$!/winpid > left"
# Leaves a program whose parent is gone, writes down its Windows process number, and goes on running. The pause lets
# the program be started for good: until then its number is the one of the shell's copy.
ORPHAN = "(sleep 30 & sleep 1; cat /proc/$!/winpid > orphan); sleep 30"

ODD_ARGUMENTS = [
    "a b", 'dq"uote', "sq'uote", "Do\u00e9", "*", "back\\slash", "trailing\\", "$HOME", "", "%PATH%", "l1\nl2",
    "a;b&c|d",
]


@pytest.fixture
def root(tmp_path: pathlib.Path) -> pathlib.Path:
    """A workspace with a space and an accent in its name."""
    workspace = tmp_path / "Jane Do\u00e9"
    workspace.mkdir()
    return workspace


async def run(root: pathlib.Path, *cmd: str, **args: object) -> tuple[int, str, str, bool]:
    """Run *cmd* in the workspace; give its exit code, output, error output and whether it ran out of time."""
    output = {"stdout": b"", "stderr": b""}
    code, timed_out = None, False
    async for event in run_exec(1, {"cmd": list(cmd), "timeout_s": 60, **args}, str(root), WorkspaceLockTable()):
        if event.event == "exit":
            code, timed_out = event.data["code"], event.data.get("timed_out", False)
        else:
            output[event.event] += base64.b64decode(event.data["data_b64"])
    return code, output["stdout"].decode(), output["stderr"].decode(), timed_out


def alive(pid: int) -> bool:
    """Whether a Windows process runs. (``os.kill(pid, 0)`` would end it there.)"""
    listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=True)
    return str(pid) in listed.stdout.split()


async def gone(pid: int) -> None:
    for _ in range(100):
        if not alive(pid):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"process {pid} is still running")


async def written(path: pathlib.Path) -> str:
    """What a command wrote, once the whole line is there."""
    for _ in range(600):
        if path.is_file() and (text := path.read_text()).endswith("\n"):
            return text
        await asyncio.sleep(0.05)
    raise AssertionError(f"{path.name} was not written")


# --- the shell and its programs ------------------------------------------------------------------------------------


@pytest.mark.parametrize("shell", ["/bin/sh", "sh", "/bin/bash", "bash"])
async def test_a_shell_is_the_one_of_git(root: pathlib.Path, shell: str) -> None:
    code, out, err, _ = await run(root, shell, "-c", "uname -o; pwd -W")

    assert code == 0, err
    system, where = out.splitlines()
    assert system == "Msys"  # not the Linux of WSL, whose bash.exe is in System32
    assert os.path.samefile(where, root)


async def test_unix_programs_are_found(root: pathlib.Path) -> None:
    code, _, err, _ = await run(root, "mkdir", "-p", "a/b")
    assert code == 0, err
    assert (root / "a" / "b").is_dir()

    assert (await run(root, "ls", "a"))[:2] == (0, "b\n")
    assert (await run(root, "/usr/bin/env", "echo", "found"))[:2] == (0, "found\n")


async def test_python3_is_the_python_of_the_runtime(root: pathlib.Path) -> None:
    script = "import sys; print(sys.executable)"
    for command in (["python3", "-c", script], ["sh", "-c", f"python3 -c '{script}'"]):
        code, out, err, _ = await run(root, *command)
        assert code == 0, err
        assert os.path.samefile(out.strip(), sys.executable), out

    code, out, err, _ = await run(root, "python3", "--version")
    assert code == 0 and out.startswith("Python 3"), err


async def test_pipes_git_and_exit_codes(root: pathlib.Path) -> None:
    code, out, err, _ = await run(root, "sh", "-c", "git --version | cut -c1-11; exit 7")

    assert (code, out) == (7, "git version\n"), err


async def test_ten_mebibytes_of_output(root: pathlib.Path) -> None:
    code, out, err, _ = await run(root, "head", "-c", str(10 * 2**20), "/dev/zero")

    assert code == 0, err
    assert len(out) == 10 * 2**20


# --- arguments, environment and text -------------------------------------------------------------------------------


async def test_arguments_arrive_as_given(root: pathlib.Path) -> None:
    script = "import json, sys; print(json.dumps(sys.argv[1:]))"

    code, out, err, _ = await run(root, "python3", "-c", script, *ODD_ARGUMENTS)

    assert code == 0, err
    assert json.loads(out) == ODD_ARGUMENTS


async def test_a_wire_path_reaches_a_windows_program_in_its_own_form(root: pathlib.Path) -> None:
    (root / "a.txt").write_bytes(b"found")
    script = "import sys; print(open(sys.argv[1]).read())"

    code, out, err, _ = await run(root, "python3", "-c", script, f"{to_wire(root)}/a.txt")

    assert (code, out.strip()) == (0, "found"), err


async def test_a_command_longer_than_a_command_line_can_be(root: pathlib.Path) -> None:
    code, out, err, _ = await run(root, "sh", "-c", 'printf %s "$1" | wc -c', "sh", "x" * 100_000)

    assert (code, out.strip()) == (0, "100000"), err


async def test_the_environment_of_the_command(root: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIMER_TEST_CASE", "the runtime's")
    look = 'echo "$Primer_Test_Case|$PRIMER_TEST_CASE"; env | grep -c _PRIMER_COMMAND'

    _, out, err, _ = await run(root, "sh", "-c", look, env={"Primer_Test_Case": "the command's"})

    # one name whatever its case, as Windows has it; and nothing left of how the command travelled
    assert out == "the command's|\n0\n", err


async def test_a_path_the_command_brings_in_another_case_keeps_python3(root: pathlib.Path) -> None:
    look = 'echo "$PATH"; command -v python3'

    code, out, err, _ = await run(root, "sh", "-c", look, env={"Path": "C:\\primer-nowhere"})

    assert code == 0, err
    path, python3 = out.splitlines()
    assert "/c/primer-nowhere" in path
    assert "primer-python3-" in python3


async def test_python_prints_utf8(root: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)

    code, out, err, _ = await run(root, "python3", "-c", "print('Do\\u00e9 \\u2603')")

    assert (code, out.strip()) == (0, "Do\u00e9 \u2603"), err


async def test_without_git_the_refusal_says_what_to_install(
    root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")

    with pytest.raises(OpError) as refused:
        await run(root, "echo", "x")

    assert refused.value.code == ErrorCode.EUNSUPPORTED
    assert "Git for Windows is not installed" in refused.value.message


def test_a_git_that_names_its_folder_with_an_accent_is_understood(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = tmp_path / "Jane Do\u00e9" / "Git"  # where an install for one user puts it
    (git / "bin").mkdir(parents=True)
    (git / "bin" / "sh.exe").write_bytes(b"")
    (tmp_path / "answer.txt").write_bytes(f"{git.as_posix()}/mingw64/libexec/git-core\n".encode())  # git writes UTF-8
    (tmp_path / "git.cmd").write_text('@type "%~dp0answer.txt"\n')
    monkeypatch.setenv("PATH", str(tmp_path))

    assert winjob.find_sh() == str(git / "bin" / "sh.exe")


async def test_a_git_that_does_not_answer_is_said_and_asked_again(
    root: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = subprocess.run(["git", "--exec-path"], capture_output=True, encoding="utf-8", check=True).stdout.strip()
    fake = tmp_path / "git.cmd"
    # git.exe may only start the real git: what it started goes on after it is ended, holding what it writes to
    fake.write_text("@%SystemRoot%\\System32\\ping.exe -n 30 127.0.0.1\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(winjob, "_GIT_ANSWERS_S", 2)
    started = time.monotonic()

    with pytest.raises(OpError) as refused:
        await run(root, "echo", "x")

    assert "did not answer" in refused.value.message
    assert time.monotonic() - started < 15

    fake.write_text(f"@echo {real}\n")
    assert (winjob.find_sh() or "").endswith("\\bin\\sh.exe")


# --- stopping ------------------------------------------------------------------------------------------------------


async def test_a_timeout_ends_a_program_whose_parent_is_gone(root: pathlib.Path) -> None:
    started = time.monotonic()

    *_, timed_out = await run(root, "sh", "-c", ORPHAN, timeout_s=8)

    assert timed_out
    assert time.monotonic() - started < 20
    assert not alive(int((root / "orphan").read_text()))


async def test_a_cancel_ends_a_program_whose_parent_is_gone(root: pathlib.Path) -> None:
    running = asyncio.create_task(run(root, "sh", "-c", ORPHAN))
    pid = int(await written(root / "orphan"))
    assert alive(pid)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert not alive(pid)


async def test_nothing_gets_out_before_the_job_holds_the_command(
    root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add = winjob.Job.add

    def late(job: winjob.Job, pid: int) -> None:
        time.sleep(2)  # long enough for a command that was not started suspended to leave a program outside
        add(job, pid)

    monkeypatch.setattr(winjob.Job, "add", late)

    await run(root, "sh", "-c", "(sleep 30 & sleep 0.5; cat /proc/$!/winpid > orphan); sleep 30", timeout_s=8)

    assert not alive(int((root / "orphan").read_text()))


async def test_a_finished_command_leaves_its_background_program_running(root: pathlib.Path) -> None:
    code, _, err, timed_out = await run(root, "sh", "-c", LEAVE)
    assert (code, timed_out) == (0, False), err
    pid = int((root / "left").read_text())
    try:
        assert alive(pid)
    finally:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def connect(session: aiohttp.ClientSession, port: int) -> aiohttp.ClientWebSocketResponse:
    for _ in range(200):
        try:
            ws = await session.ws_connect(
                f"http://127.0.0.1:{port}/", headers={"Authorization": "Bearer testtoken"}
            )
            break
        except aiohttp.ClientConnectionError:
            await asyncio.sleep(0.1)
    else:
        raise AssertionError("the runtime did not start")
    await ws.send_json({"req_id": 0, "op": "hello", "args": {"protocol": PROTOCOL_VERSION, "client": "test/0"}})
    assert (await ws.receive_json())["ok"]
    return ws


@contextlib.asynccontextmanager
async def runtime_in(root: pathlib.Path) -> AsyncIterator[tuple[aiohttp.ClientWebSocketResponse, int]]:
    """The runtime as a program of its own, started in the workspace as the machine program starts it; gives a
    connection to it and its process number."""
    port = free_port()
    environment = {
        **os.environ,
        "PRIMER_RUNTIME_TOKEN": "testtoken",
        "WORKSPACE_ROOT": str(root),
        "RUNTIME_HOST": "127.0.0.1",
        "RUNTIME_PORT": str(port),
        "PYTHONPATH": str(pathlib.Path(__file__).parents[1]),
    }
    # It says which process it is: the python.exe of a virtual environment only starts the real one.
    start = "import os; print(os.getpid(), flush=True); from primer_runtime.server import main; main()"
    launcher = subprocess.Popen(
        [sys.executable, "-P", "-c", start], cwd=root, env=environment, stdout=subprocess.PIPE, text=True
    )
    try:
        runtime = int(launcher.stdout.readline())
        async with aiohttp.ClientSession() as session:
            yield await connect(session, port), runtime
    finally:
        launcher.kill()
        launcher.wait()


async def outcome(ws: aiohttp.ClientWebSocketResponse) -> dict:
    """The frame that ends a request: the exit of a command, or an answer."""
    while True:
        frame = await ws.receive_json()
        if frame.get("event") == "exit" or "ok" in frame:
            return frame


async def test_the_commands_end_with_a_runtime_that_is_killed(root: pathlib.Path) -> None:
    async with runtime_in(root) as (ws, runtime):
        await ws.send_json({"req_id": 1, "op": "exec", "args": {"cmd": ["sh", "-c", LEAVE]}})
        await outcome(ws)
        left = int((root / "left").read_text())
        await ws.send_json({"req_id": 2, "op": "exec", "args": {"cmd": ["sh", "-c", ORPHAN]}})
        running = int(await written(root / "orphan"))
        assert alive(left) and alive(running)

        os.kill(runtime, signal.SIGTERM)  # on Windows TerminateProcess, what Task Manager does

        await gone(running)
        await gone(left)


async def test_a_git_lying_in_the_workspace_is_never_run(root: pathlib.Path) -> None:
    # The runtime's current folder is the workspace, and Windows looks there first for a program.
    shutil.copy(pathlib.Path(os.environ["SystemRoot"], "System32", "hostname.exe"), root / "git.exe")

    async with runtime_in(root) as (ws, _):
        await ws.send_json({"req_id": 1, "op": "exec", "args": {"cmd": ["echo", "ran"]}})
        frame = await outcome(ws)
        assert frame.get("event") == "exit" and frame["data"]["code"] == 0, frame
        content = base64.b64encode(b"x").decode()
        await ws.send_json(
            {"req_id": 2, "op": "state_commit", "args": {"files": {"a.txt": content}, "message": "m"}}
        )
        frame = await outcome(ws)
        assert frame["ok"], frame


# --- git -------------------------------------------------------------------------------------------------------------


async def test_a_slow_git_takes_the_git_it_started_with_it(root: pathlib.Path, monkeypatch) -> None:
    """``git`` on the path only starts the real git and waits for it: ending the first alone leaves that one running."""
    number = root / "number"
    real_git = (
        "import os, pathlib, sys, time; "
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n'); time.sleep(40)"
    )
    starter = (
        "import subprocess, sys; "
        f"subprocess.run([sys.executable, '-c', {real_git!r}, sys.argv[1]], stdout=sys.stdout, stderr=sys.stderr)"
    )
    real = asyncio.create_subprocess_exec

    async def start(*argv: str, **options: object) -> asyncio.subprocess.Process:
        if argv[0] == "git" and "commit" in argv:
            argv = (sys._base_executable, "-c", starter, str(number))
        return await real(*argv, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(ops, "_subprocess_timeout", lambda: 5.0)
    before = time.monotonic()

    with pytest.raises(OpError, match="timed out"):
        await ops.state_commit({"files": {"a.txt": base64.b64encode(b"x").decode()}, "message": "one"}, str(root))

    assert time.monotonic() - before < 20  # the request answers at its limit, not when the real git ends
    await gone(int(await written(number)))

