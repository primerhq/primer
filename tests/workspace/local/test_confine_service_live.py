"""A sandbox that holds a service and hides folders, run for real.

A runner's folder with its key file and two workspaces; commands and a whole ``primer_runtime.server`` run in
workspace ``a``. Every refusal has its control: the same thing with the rule off gets the answer. Only files,
sockets and terminals made here are used.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import primer_runtime
from primer.workspace.local import confine as c
from primer.workspace.runtime.runtime_client import RuntimeClient

_LEVEL = c._detect_level()
_DARWIN = sys.platform == "darwin"
pytestmark = pytest.mark.skipif(
    _LEVEL is c.ExecIsolation.UNAVAILABLE or shutil.which("git") is None, reason="this host cannot sandbox, or has no git"
)

RUNTIME_DIR = Path(primer_runtime.__file__).resolve().parents[1]
SECRET = "made-up-secret-3310"


class _Machine:
    """A runner's folder: its key file and two workspaces, outside every temp folder."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.home = base / "home"
        self.runner = base / "runner"
        self.key = self.runner / "key.pem"
        self.a = self.runner / "workspaces" / "a"
        self.b = self.runner / "workspaces" / "b"
        for folder in (self.home, self.a, self.b):
            folder.mkdir(parents=True)
        self.key.write_text(SECRET)
        (self.b / "secret.txt").write_text(SECRET)
        (self.a / "own.txt").write_text("own-content")

    def policy(self, **extra: object) -> c.ConfinePolicy:
        policy = c.ConfinePolicy(
            user_home=self.home,
            primer_home=self.home / ".primer",
            config_path=None,
            db_file=None,
            loopback_ports=(),
            toolchain_dirs=(),
            toolchain_roots=(),
            level=_LEVEL,
            bwrap=shutil.which("bwrap") or "/usr/bin/bwrap",
        )
        return replace(policy, **extra)

    def run(self, command: str, policy: c.ConfinePolicy, *, service: c.ServiceAccess | None = None,
            root: Path | None = None) -> tuple[int, str]:
        root = root or self.a
        c.prepare_workspace(root, policy)
        argv = c.confine(command, workspace_root=root, policy=policy, shell=True, service=service)
        env = c.confined_env({"PATH": os.environ["PATH"]}, workspace_root=root, policy=policy)
        done = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr


@pytest.fixture
def machine() -> Iterator[_Machine]:
    base = Path(tempfile.mkdtemp(prefix="psk-", dir="/var/tmp")).resolve()
    try:
        yield _Machine(base)
    finally:
        c.discard_workspace_temp(base / "runner" / "workspaces" / "a")
        shutil.rmtree(base, ignore_errors=True)


_READS = {
    "the key file": "cat {key}",
    "a neighbour's file": "cat {b}/secret.txt",
    "the key file through a link": "ln -sfn {key} k && cat k",
    "a neighbour through a link": "ln -sfn {b} n && cat n/secret.txt",
}


@pytest.mark.parametrize("what", list(_READS))
def test_a_hidden_folder_is_not_read(machine: _Machine, what: str) -> None:
    command = _READS[what].format(key=machine.key, b=machine.b)

    rc, out = machine.run(command, machine.policy())
    assert SECRET in out, f"control failed: {out}"

    rc, out = machine.run(command, machine.policy(hidden_dirs=(machine.runner,)))
    assert rc != 0 and SECRET not in out, out


def test_a_hidden_folder_is_not_listed(machine: _Machine) -> None:
    command = f"ls {machine.runner} {machine.runner}/workspaces"

    rc, out = machine.run(command, machine.policy())
    assert "key.pem" in out and "\nb\n" in f"\n{out}\n", f"control failed: {out}"

    rc, out = machine.run(command, machine.policy(hidden_dirs=(machine.runner,)))
    assert "key.pem" not in out and "\nb\n" not in f"\n{out}\n", out


@pytest.mark.parametrize(
    "command",
    [
        "echo x > {b}/made",
        "echo x > {runner}/made",
        "mkdir {runner}/made",
        "mv {b} {a}/taken",
        "mv {runner} {base}/moved",
        "rm -rf {b}",
    ],
)
def test_a_hidden_folder_is_not_written(machine: _Machine, command: str) -> None:
    command = command.format(a=machine.a, b=machine.b, runner=machine.runner, base=machine.base)

    rc, out = machine.run(command, machine.policy(hidden_dirs=(machine.runner,)))

    # ``rm -f`` calls a file it may not see gone: the host's own look decides.
    assert rc != 0 or command.startswith("rm -rf"), out
    assert (machine.b / "secret.txt").read_text() == SECRET
    assert not (machine.b / "made").exists() and not (machine.runner / "made").exists()
    assert not (machine.base / "moved").exists() and not (machine.a / "taken").exists()


def test_the_workspace_in_a_hidden_folder_works(machine: _Machine) -> None:
    command = (
        'cat own.txt && git init -q g && git -C g -c user.email=a@b -c user.name=n commit -q --allow-empty -m m'
        ' && echo scratch > "$TMPDIR/t" && cat "$TMPDIR/t" && cd g && pwd'
    )

    rc, out = machine.run(command, machine.policy(hidden_dirs=(machine.runner,), private_tmp=True))

    assert rc == 0 and "own-content" in out and "scratch" in out, out
    assert out.strip().endswith("workspaces/a/g")


@pytest.mark.skipif(not _DARWIN, reason="only the macOS sandbox can write the shared temp folder today")
def test_a_hidden_folder_in_the_temp_folder_is_closed_too(machine: _Machine) -> None:
    with tempfile.TemporaryDirectory(prefix="psk-") as shared:
        hidden = Path(shared).resolve()
        (hidden / "key").write_text(SECRET)
        command = f"cat {hidden}/key; echo x > {hidden}/made"

        rc, out = machine.run(command, machine.policy())
        assert SECRET in out and (hidden / "made").exists(), f"control failed: {out}"
        (hidden / "made").unlink()

        rc, out = machine.run(command, machine.policy(hidden_dirs=(hidden,)))
        assert SECRET not in out and not (hidden / "made").exists(), out


_SHARED = sorted({str(Path(p).resolve()) for p in (tempfile.gettempdir(), "/tmp", "/var/tmp")})


@pytest.mark.parametrize("folder", _SHARED)
def test_a_private_temp_folder_closes_the_shared_ones(machine: _Machine, folder: str) -> None:
    with tempfile.TemporaryDirectory(prefix="psk-", dir=folder) as other:
        theirs = Path(other).resolve() / "theirs"
        theirs.write_text(SECRET)
        command = f"cat {theirs}; echo x > {theirs.parent}/made"
        rc, out = machine.run(command, machine.policy())
        # Linux has its own /tmp with or without the option.
        if _DARWIN or not theirs.is_relative_to("/tmp"):
            assert SECRET in out, f"control failed: {out}"
        (theirs.parent / "made").unlink(missing_ok=True)

        rc, out = machine.run(command, machine.policy(private_tmp=True))

        assert SECRET not in out, out
        assert not (theirs.parent / "made").exists()


def test_a_deep_workspace_keeps_its_own_temp_folder(machine: _Machine) -> None:
    deep = machine.runner / "workspaces" / ("d" * 80)
    deep.mkdir()
    try:
        rc, out = machine.run(
            'echo ok > "$TMPDIR/t" && cat "$TMPDIR/t" && mktemp', machine.policy(private_tmp=True), root=deep
        )
        assert rc == 0 and "ok" in out, out
    finally:
        c.discard_workspace_temp(deep)


@pytest.mark.parametrize("closed_as", ["HOME", "another home"])
def test_read_roots_open_a_linked_interpreter_and_nothing_else(machine: _Machine, closed_as: str) -> None:
    home = machine.home
    extra = {} if closed_as == "HOME" else {"user_home": machine.base / "own", "other_homes": (home,)}
    (home / "real" / "bin").mkdir(parents=True)
    tool = home / "real" / "bin" / "tool"
    tool.write_text("#!/bin/sh\necho ran\n")
    tool.chmod(0o755)
    minor = home / "pythons" / "minor"
    minor.parent.mkdir()
    minor.symlink_to(home / "real")
    (home / "venv" / "bin").mkdir(parents=True)
    (home / "venv" / "bin" / "tool").symlink_to(minor / "bin" / "tool")
    (home / "secret").write_text(SECRET)
    entry = home / "venv" / "bin" / "tool"
    service = c.ServiceAccess(port=_free_port(), read_roots=(entry, home / "venv", minor))
    look = f"test -d {home} && test -d {home}/pythons"

    rc, out = machine.run(str(entry), machine.policy(**extra))
    assert rc != 0, f"control failed: {out}"
    rc, out = machine.run(str(entry), machine.policy(**extra), service=service)
    assert rc == 0 and "ran" in out, out
    rc, out = machine.run(f"cat {home}/secret", machine.policy(**extra), service=service)
    assert SECRET not in out, out

    # The folders above are seen, not listed: a framework build of Python looks up the folder it was started from.
    rc, out = machine.run(look, machine.policy(**extra))
    assert rc != 0, f"control failed: {out}"
    rc, out = machine.run(look, machine.policy(**extra), service=service)
    assert rc == 0, out
    rc, out = machine.run(f"ls {home}", machine.policy(**extra), service=service)
    assert "secret" not in out, out


def test_a_read_root_inside_a_hidden_folder_opens_that_part_only(machine: _Machine) -> None:
    part = machine.runner / "tools" / "python"
    part.mkdir(parents=True)
    (part / "lib.txt").write_text("library")
    service = c.ServiceAccess(port=_free_port(), read_roots=(part,))
    policy = machine.policy(hidden_dirs=(machine.runner,))

    rc, out = machine.run(f"cat {part}/lib.txt", policy)
    assert "library" not in out, out
    rc, out = machine.run(f"test -d {part.parent}", policy)
    assert rc != 0, f"control failed: {out}"
    rc, out = machine.run(f"test -d {part.parent}", policy, service=service)
    assert rc == 0, out
    rc, out = machine.run(f"cat {part}/lib.txt; cat {machine.key} {machine.b}/secret.txt", policy, service=service)
    assert "library" in out and SECRET not in out, out
    rc, out = machine.run(f"echo changed > {part}/lib.txt", policy, service=service)
    assert rc != 0 and (part / "lib.txt").read_text() == "library", out


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.asynccontextmanager
async def _runtime(machine: _Machine) -> AsyncIterator[tuple[RuntimeClient, int]]:
    """``primer_runtime.server`` in workspace ``a``, confined as a runner starts it."""
    prefix = Path(sys.prefix).resolve()
    home = Path.home().resolve()
    # The interpreter's folder is closed like a home, so only the read roots open it.
    policy = machine.policy(
        user_home=home if prefix.is_relative_to(home) else prefix.parent,
        hidden_dirs=(machine.runner,),
        private_tmp=True,
    )
    port = _free_port()
    service = c.ServiceAccess(port=port, read_roots=c.own_python_roots())
    c.prepare_workspace(machine.a, policy)
    argv = c.confine(
        [sys.executable, "-m", "primer_runtime.server"],
        workspace_root=machine.a, policy=policy, shell=False, service=service,
    )
    env = {
        "PATH": os.environ["PATH"],
        "RUNTIME_HOST": "127.0.0.1",
        "RUNTIME_PORT": str(port),
        "WORKSPACE_ROOT": str(machine.a),
        "PYTHONPATH": str(RUNTIME_DIR),
        "PRIMER_RUNTIME_PARENT_PIPE": "1",
    }
    if _DARWIN:
        env["WATCHFILES_FORCE_POLLING"] = "1"
    server = subprocess.Popen(
        argv, cwd=machine.a, env=c.confined_env(env, workspace_root=machine.a, policy=policy),
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
    )
    assert server.stdin is not None
    server.stdin.write(b"made-up-token\n")
    server.stdin.flush()
    client = RuntimeClient(url=f"ws://127.0.0.1:{port}/", token="made-up-token")
    try:
        for _ in range(100):
            if server.poll() is not None:
                pytest.fail(f"the runtime stopped: {server.stderr.read().decode()[-2000:]}")
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            await asyncio.sleep(0.1)
        await client.connect()
        yield client, port
    finally:
        await client.aclose()
        server.stdin.close()
        try:
            server.wait(timeout=20)
        finally:
            server.kill()
            server.wait(timeout=10)


async def _output(client: RuntimeClient, command: str) -> str:
    done = await client.exec(command, timeout_s=60)
    return f"{done.exit_code}|{done.stdout}{done.stderr}"


async def test_a_confined_runtime_serves_its_workspace(machine: _Machine) -> None:
    async with _runtime(machine) as (client, port):
        await client.write_file(str(machine.a / "made.txt"), b"written")
        out = await _output(client, "cat made.txt && git init -q g && git -C g status --short && echo git-ran")
        assert out.startswith("0|written") and "git-ran" in out, out
        out = await _output(client, f"{shlex.quote(sys.executable)} -c 'print(6 * 7)'")
        assert out == "0|42\n", out
        out = await _output(client, f"cat {machine.key} {machine.b}/secret.txt")
        assert SECRET not in out, out

        watch = client.watch([str(machine.a)], ["create", "modify"])
        first = asyncio.ensure_future(anext(watch))
        await asyncio.sleep(1)
        await client.write_file(str(machine.a / "watched.txt"), b"x")
        async with asyncio.timeout(15):
            change = await first
            # ``write_file`` writes beside the file and renames: that temporary name may be seen first.
            while not change.path.endswith("/watched.txt"):
                change = await anext(watch)
        await watch.aclose()


async def test_a_confined_runtime_stops_its_own_commands_and_no_others(machine: _Machine) -> None:
    other = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        async with _runtime(machine) as (client, _port):
            out = await _output(client, "sleep 30 & kill $! && wait; echo stopped-own")
            assert "stopped-own" in out and "not permitted" not in out, out
            out = await _output(client, f"kill {other.pid} && echo KILLED")
            assert "KILLED" not in out and other.poll() is None, out

            # A command past its deadline is stopped by the runtime, which is inside the sandbox itself.
            late = machine.a / "late.txt"
            with pytest.raises(Exception, match="after 1s"):
                await client.exec(f"sleep 3; echo late > {shlex.quote(str(late))}", timeout_s=1)
            await asyncio.sleep(4)
            assert not late.exists()
    finally:
        other.kill()
        other.wait()


async def test_a_confined_runtime_opens_only_its_own_terminals(machine: _Machine) -> None:
    master, slave = os.openpty()
    try:
        theirs = os.ttyname(slave)
        read = (
            f"{shlex.quote(sys.executable)} -c \"import os; os.open('{theirs}', os.O_RDONLY | os.O_NOCTTY"
            " | os.O_NONBLOCK); print('OPENED')\""
        )
        write = read.replace("O_RDONLY", "O_WRONLY")
        assert subprocess.run(read, shell=True, capture_output=True, text=True).stdout == "OPENED\n"

        async with _runtime(machine) as (client, _port):
            for command in (read, write):
                out = await _output(client, command)
                assert "OPENED" not in out, out

            # Its own terminal is read both ways: as the controlling terminal and by its name.
            # The shell then waits: macOS may throw away what nobody has read when the last program on it ends.
            own = (
                'echo ready; IFS= read -r a < /dev/tty && IFS= read -r b < "$(tty)" && echo "got:$a:$b"; tty'
                "; read -r _"
            )
            pty = await client.open_pty(cmd=["/bin/sh", "-c", own])
            text, sent = b"", False
            async with asyncio.timeout(30):
                async for frame in pty.events():
                    text += frame.data
                    if not sent and b"ready" in text:
                        await pty.stdin(b"one\ntwo\n")
                        sent = True
                    if b"/dev/ttys" in text or b"/dev/pts/" in text:
                        break
            await pty.close()
            assert b"got:one:two" in text and (b"/dev/ttys" in text or b"/dev/pts/" in text), text
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.skipif(not _DARWIN, reason="bwrap shares the network and cannot filter ports")
async def test_a_confined_runtime_listens_on_its_one_port_only(machine: _Machine) -> None:
    listen = (
        f"{shlex.quote(sys.executable)} -c \"import socket, sys; s = socket.socket(); "
        "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); print('LISTENING')\" "
    )
    async with _runtime(machine) as (client, port):
        other = _free_port()
        assert subprocess.run(f"{listen}{other}", shell=True, capture_output=True, text=True).stdout == "LISTENING\n"
        out = await _output(client, f"{listen}{other}")
        assert "LISTENING" not in out, out


@pytest.mark.parametrize("where", ["home/.docker/run/docker.sock", "engine.sock"])
async def test_a_confined_runtime_cannot_reach_a_container_engine(machine: _Machine, where: str) -> None:
    path = machine.base / where
    path.parent.mkdir(parents=True, exist_ok=True)
    link = machine.a / "engine-link.sock"
    link.symlink_to(path)
    client_code = (
        "import socket, sys; s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(sys.argv[1]); "
        "print('CONNECTED')"
    )
    connect = f"{shlex.quote(sys.executable)} -c {shlex.quote(client_code)}"
    with socket.socket(socket.AF_UNIX) as engine:
        engine.bind(str(path))
        engine.listen(8)
        done = subprocess.run(f"{connect} {shlex.quote(str(path))}", shell=True, capture_output=True, text=True)
        assert done.stdout == "CONNECTED\n", done.stderr

        async with _runtime(machine) as (client, _port):
            for target in (path, link):
                out = await _output(client, f"{connect} {shlex.quote(str(target))}")
                assert "CONNECTED" not in out, out
