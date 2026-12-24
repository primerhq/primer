"""Live sandbox tests: a confined command really runs in the platform sandbox.

Spec docs/superpowers/specs/2026-12-09-sandboxed-workspace-exec-design.md
section 6. These spawn the REAL sandbox (``sandbox-exec`` on macOS, ``bwrap``
on Linux) through the three spawn points (the exec tool, the template init
commands, the terminal) and pin what a non-privileged command can and cannot
do, plus what a privileged one still can (today's behaviour).

Skipped where the platform cannot sandbox: the policy level comes from the
same detection the boot-time policy runs (``sandbox-exec`` present on macOS;
``bwrap`` installed with user namespaces on Linux), and an UNAVAILABLE level
skips the module.

Two harness notes, both learned by probing seatbelt on this platform:
- every policy path is RESOLVED: seatbelt matches filters against resolved
  paths, and an unresolved ``/var``-style symlink in a deny silently misses
  while the broad allow wins (the production home carries no symlink);
- the fake home sits OUTSIDE the system temp dir: the profile allows the
  temp dir after the home deny (last-match-wins), so a home under the temp
  dir would be re-allowed and the denials would prove nothing.
"""

from __future__ import annotations

import asyncio
import http.server
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

import primer.workspace.local.confine as confine_mod
from primer import cli
from primer.api.config import AppConfig, RuntimeMode
from primer.model.except_ import BadRequestError
from primer.model.providers.storage import SqliteConfig, StorageProviderConfig, StorageProviderType
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.confine import (
    ConfinePolicy,
    ExecIsolation,
    _detect_level,
    build_policy,
)
from primer.workspace.local.tools.exec_ import Exec, ExecArgs
from primer.workspace.local.pty_host import LocalPtySession


def _template(*, privileged: bool = False) -> WorkspaceTemplate:
    return WorkspaceTemplate(
        description="live sandbox template",
        provider_id="local-1",
        backend=LocalTemplateConfig(privileged=privileged),
    )


def _ctx():
    from primer.workspace.tool import ToolCallContext

    return ToolCallContext.model_construct(
        workspace_id="ws-1",
        session_id="s-1",
        agent_id="a-1",
        call_id="c-1",
        abort=asyncio.Event(),
        session=None,
    )


class _Live:
    """One live environment: a fake home with the deniable sentinels, a
    workspace root outside it, and the installed policy."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.home = (base / "home").resolve()
        self.root = (base / "ws").resolve()
        self.config = self.home / ".primer" / "config.yaml"
        self.db = self.home / ".primer" / "db" / "data.sqlite"
        self.ssh_key = self.home / ".ssh" / "id_rsa"
        self.other_ws = self.home / "workspaces" / "other" / "secret.txt"
        self.root.mkdir(parents=True)
        self.config.parent.mkdir(parents=True)
        self.db.parent.mkdir(parents=True)
        self.ssh_key.parent.mkdir(parents=True)
        self.other_ws.parent.mkdir(parents=True)
        self.config.write_text("TOPSECRET")
        self.db.write_text("DBBYTES")
        self.ssh_key.write_text("KEYMATERIAL")
        self.other_ws.write_text("OTHERWS")

    @property
    def deniable(self) -> list[tuple[Path, str]]:
        """Each deniable file with the sentinel its contents must never show."""
        return [
            (self.config, "TOPSECRET"),
            (self.db, "DBBYTES"),
            (self.ssh_key, "KEYMATERIAL"),
            (self.other_ws, "OTHERWS"),
        ]


@pytest.fixture
def live(tmp_path, monkeypatch):
    """Install a real-level policy over a fake home outside the temp dir.

    The base dir goes to ``/var/tmp`` deliberately: on macOS the system
    temp dir (``/var/folders/...``) is allowed after the home deny, and on
    Linux the temp dir IS ``/tmp``, which the bwrap line re-binds -- either
    way a home under it would be re-allowed.
    """
    base = Path(tempfile.mkdtemp(prefix="primer-sbx-live-", dir="/var/tmp"))
    level = _detect_level()
    if level is ExecIsolation.UNAVAILABLE:
        shutil.rmtree(base, ignore_errors=True)
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    env = _Live(base)
    policy = ConfinePolicy(
        user_home=env.home,
        primer_home=env.home / ".primer",
        config_path=env.config,
        db_file=env.db,
        loopback_ports=(),
        # The interpreter running the tests lives under the real home; its
        # directory rides the boot-time PATH rule, so the confined command
        # can run it. The real home is not the denied one here, so no
        # toolchain roots are needed.
        toolchain_dirs=(Path(sys.executable).parent.resolve(),),
        toolchain_roots=(),
        level=level,
    )
    monkeypatch.setattr(confine_mod, "_POLICY", policy)
    try:
        yield env, policy
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def _exec(env: _Live, command: str, *, privileged: bool = False, timeout_ms: int = 30_000):
    tool = Exec(env.root, template=_template(privileged=privileged))
    return await tool.execute(
        ExecArgs(command=command, description="live sandbox probe", timeout_ms=timeout_ms),
        _ctx(),
    )


async def _pty(env: _Live, cmd: list[str]) -> bytes:
    session = LocalPtySession(root=env.root, template=_template(), cmd=cmd)
    await session.start()
    out = b""

    async def _drain() -> None:
        nonlocal out
        async for chunk in session.output():
            out += chunk

    try:
        await asyncio.wait_for(_drain(), timeout=15)
    finally:
        await session.close()
    return out


#: What the server answers. The tests look for it in all a command wrote, traceback paths included, and the folders of a
#: test have random names: no such name holds a hyphenated word like this one.
_SERVER_SAYS = "the-server-was-reached"


def _loopback_server() -> tuple[http.server.HTTPServer, int, threading.Thread]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(_SERVER_SAYS.encode())

        def log_message(self, *args) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1], thread


# ProxyHandler({}): the probe hits the port directly; the host's system
# proxy or PAC must never stand in for the sandbox (review N1).
_CLIENT = (
    "import sys, urllib.request\n"
    "print(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(sys.argv[1], timeout=5).read().decode())\n"
)


# ---- what a confined command CAN do ------------------------------------------------


@pytest.mark.asyncio
async def test_a_confined_command_writes_its_workspace(live) -> None:
    env, _ = live
    result = await _exec(env, "echo hi > note.txt && cat note.txt")
    assert result.metadata["exit_code"] == 0
    assert "hi" in result.output
    assert (env.root / "note.txt").read_text() == "hi\n"
    # The per-workspace HOME exists before the command runs (the mkdir
    # hand-off from Task 2): a command that writes to $HOME succeeds.
    home_write = await _exec(env, 'echo home-ok > "$HOME/probe" && cat "$HOME/probe"')
    assert home_write.metadata["exit_code"] == 0, home_write.output
    assert "home-ok" in home_write.output


@pytest.mark.asyncio
async def test_a_confined_command_runs_git_and_python(live) -> None:
    """Spec 6: a confined command runs ``git status`` and ``python -c``."""
    env, _ = live
    subprocess.run(["git", "init", "-q", str(env.root)], check=True)
    git = await _exec(env, "git status --porcelain")
    assert git.metadata["exit_code"] == 0, git.output
    py = await _exec(env, f'"{sys.executable}" -c "print(42)"')
    assert py.metadata["exit_code"] == 0, py.output
    assert "42" in py.output


@pytest.mark.asyncio
async def test_a_confined_command_reaches_a_loopback_server(live) -> None:
    """Spec 6: it reaches a loopback server the test started for it (the
    server's port is not one of the policy's denied ports)."""
    env, _ = live
    server, port, thread = _loopback_server()
    try:
        (env.root / "client.py").write_text(_CLIENT)
        result = await _exec(env, f'"{sys.executable}" client.py http://127.0.0.1:{port}/')
        assert result.metadata["exit_code"] == 0, result.output
        assert _SERVER_SAYS in result.output
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_the_terminal_shell_gets_the_workspace_home(live) -> None:
    """The confined shell's HOME is the per-workspace home, not the real
    one (Review Focus 2: ``confined_env`` rides last)."""
    env, _ = live
    out = await _pty(env, ["/bin/sh", "-c", "echo $HOME"])
    text = out.decode(errors="replace").replace("\r", "")
    assert str(env.root / ".tmp" / "home") in text


# ---- what a confined command CANNOT do ---------------------------------------------


@pytest.mark.asyncio
async def test_a_confined_command_cannot_read_what_it_must_not(live) -> None:
    """Spec 6: the config, the database, ``~/.ssh`` and another workspace
    are unreadable to a confined command, and their contents never reach
    its output."""
    env, _ = live
    for denied, sentinel in env.deniable:
        result = await _exec(env, f"cat {denied}")
        assert result.metadata["exit_code"] != 0, (
            f"{denied} was readable: {result.output!r}"
        )
        assert sentinel not in result.output


@pytest.mark.asyncio
async def test_a_privileged_command_reads_what_the_confined_one_cannot(live) -> None:
    """Spec 6: a privileged workspace's command reads those paths -- today's
    behaviour, unwrapped."""
    env, _ = live
    result = await _exec(env, f"cat {env.config}", privileged=True)
    assert result.metadata["exit_code"] == 0, result.output
    assert "TOPSECRET" in result.output


@pytest.mark.asyncio
async def test_macos_cannot_connect_to_the_server_port(live, monkeypatch) -> None:
    """Spec 5.4/6: on macOS a connection to the server's loopback port is
    refused (the per-port deny)."""
    if sys.platform != "darwin":
        pytest.skip("the per-port deny is a macOS profile rule")
    env, base_policy = live
    server, port, thread = _loopback_server()
    try:
        (env.root / "client.py").write_text(_CLIENT)
        denied = ConfinePolicy(
            user_home=base_policy.user_home,
            primer_home=base_policy.primer_home,
            config_path=base_policy.config_path,
            db_file=base_policy.db_file,
            loopback_ports=(port,),
            toolchain_dirs=base_policy.toolchain_dirs,
            toolchain_roots=base_policy.toolchain_roots,
            level=base_policy.level,
        )
        monkeypatch.setattr(confine_mod, "_POLICY", denied)
        result = await _exec(env, f'"{sys.executable}" client.py http://127.0.0.1:{port}/')
        assert result.metadata["exit_code"] != 0, result.output
        assert _SERVER_SAYS not in result.output
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_macos_ps_cannot_list_processes(live) -> None:
    """Spec 6: a confined command cannot list other processes (macOS: the
    ``ps`` exec is refused outright)."""
    if sys.platform != "darwin":
        pytest.skip("the process-list limit is pinned per platform")
    env, _ = live
    result = await _exec(env, "ps aux")
    assert result.metadata["exit_code"] != 0, result.output


@pytest.mark.asyncio
async def test_a_command_stops_what_it_started_and_nothing_else(live) -> None:
    env, _ = live
    own = await _exec(env, 'sleep 60 & kill $! && wait $!; echo "status:$?"')
    assert "status:143" in own.output, own.output

    outside = subprocess.Popen(["sleep", "60"])
    try:
        other = await _exec(env, f"kill {outside.pid}")
        assert other.metadata["exit_code"] != 0, other.output
        assert outside.poll() is None
    finally:
        outside.kill()
        outside.wait()


# ---- the environment-read gap (spec 2026-12-22-macos-sandbox-environment-read) -----


# A throwaway probe: reads a target pid's argv and environment through the
# given KERN_PROCARGS sysctl (the read path this fix closes), and prints
# only yes/no for whether a given needle appears, never the raw buffer.
_READ_MARKER = '''
import ctypes, ctypes.util, sys

CTL_KERN = 1

def read_procargs(pid, kern_id):
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    mib = (ctypes.c_int * 3)(CTL_KERN, kern_id, pid)
    size = ctypes.c_size_t(0)
    rc = libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0)
    if rc != 0 or size.value == 0:
        return None
    buf = ctypes.create_string_buffer(size.value)
    rc = libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)
    if rc != 0:
        return None
    return buf.raw[: size.value]

pid = int(sys.argv[1])
kern_id = int(sys.argv[2])
needle = sys.argv[3].encode()
raw = read_procargs(pid, kern_id)
print("yes" if raw and needle in raw else "no")
'''


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kern_id", [49, 38], ids=["kern_procargs2", "kern_procargs_no_2"]
)
async def test_macos_cannot_read_another_programs_environment(live, kern_id) -> None:
    """Spec 5.2: a made-up marker in a throwaway program's own environment is
    readable unsandboxed (the control, so the test cannot pass by accident)
    but not from a confined command. Tried against both the current
    (``KERN_PROCARGS2``, 49) and the older, deprecated (``KERN_PROCARGS``, no
    "2", 38) system values."""
    if sys.platform != "darwin":
        pytest.skip("the KERN_PROCARGS read is a macOS-specific probe")
    env, _ = live
    marker_name = "PRIMER_SANDBOX_LIVE_TEST_MARKER"
    marker_value = f"sentinel-{os.getpid()}-{id(env)}-{kern_id}"
    needle = f"{marker_name}={marker_value}"
    target = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        env={**os.environ, marker_name: marker_value},
    )
    try:
        (env.root / "read_marker.py").write_text(_READ_MARKER)
        control = subprocess.run(
            [sys.executable, str(env.root / "read_marker.py"), str(target.pid), str(kern_id), needle],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert control.stdout.strip() == "yes", (
            f"the control read itself failed for kern_id={kern_id}: "
            f"stdout={control.stdout!r} stderr={control.stderr!r}"
        )
        result = await _exec(
            env, f'"{sys.executable}" read_marker.py {target.pid} {kern_id} "{needle}"'
        )
        assert result.metadata["exit_code"] == 0, result.output
        # Exec's foreground output is "<exit code>\n<stdout>\n<stderr>".
        stdout_line = result.output.split("\n", 1)[1].splitlines()[0]
        assert stdout_line == "no", "a confined command could read another program's environment"
    finally:
        target.terminate()
        target.wait(timeout=5)


@pytest.mark.asyncio
async def test_macos_lsof_still_lists_the_commands_own_files(live) -> None:
    """Spec 5.2: the same-sandbox allow keeps ``lsof`` working on the
    command's own shell. No pipe: a piped ``head`` would mask ``lsof``'s own
    exit code, and the FD column must actually show the shell's own
    ``cwd`` entry, not just any zero exit."""
    if sys.platform != "darwin":
        pytest.skip("lsof-on-self is a macOS-specific probe")
    env, _ = live
    result = await _exec(env, "lsof -p $$")
    assert result.metadata["exit_code"] == 0, result.output
    lines = result.output.split("\n", 1)[1].splitlines()
    assert any("cwd" in line.split() for line in lines), result.output


@pytest.mark.asyncio
async def test_linux_the_proc_environ_attempt_finds_nothing(live) -> None:
    """Spec 5.2: on Linux the same attempt through ``/proc`` finds nothing;
    a confined command already has its own PID namespace there. The
    unsandboxed control reads ``/proc/<pid>/environ`` directly first, so the
    test cannot pass by accident if ``/proc`` or the marker setup is wrong."""
    if sys.platform != "linux":
        pytest.skip("this is a Linux-specific control")
    env, _ = live
    marker_name = "PRIMER_SANDBOX_LIVE_TEST_MARKER"
    marker_value = f"sentinel-{os.getpid()}"
    needle = f"{marker_name}={marker_value}".encode()
    target = subprocess.Popen(
        ["sleep", "60"],
        env={**os.environ, marker_name: marker_value},
    )
    try:
        # A program just started shows an empty environment for a moment.
        for _ in range(500):
            control = Path(f"/proc/{target.pid}/environ").read_bytes()
            if needle in control:
                break
            await asyncio.sleep(0.01)
        assert needle in control, "the control read itself failed"
        result = await _exec(env, f"grep -a {marker_name} /proc/{target.pid}/environ")
        assert result.metadata["exit_code"] != 0, result.output
    finally:
        target.terminate()
        target.wait(timeout=5)


# ---- Review Focus 3: the timeout kills the whole sandboxed tree -------------------


@pytest.mark.asyncio
async def test_linux_timeout_kills_the_sandboxed_tree(live) -> None:
    """Review Focus 3: on Linux the exec timeout kills the whole sandboxed
    tree (``--die-with-parent``), no orphan keeps running."""
    if sys.platform != "linux":
        pytest.skip("the tree-kill pin rides the bwrap line")
    env, policy = live
    if policy.level is not ExecIsolation.BWRAP:
        pytest.skip("cannot sandbox: needs a working bwrap")
    marker = "sbx-live-kill-marker"
    with pytest.raises(BadRequestError, match="timed out"):
        await _exec(
            env,
            f'"{sys.executable}" -c "import time; time.sleep(30) # {marker}"',
            timeout_ms=700,
        )

    def _marker_running() -> bool:
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                cmdline = (proc / "cmdline").read_bytes()
            except OSError:
                continue
            if marker.encode() in cmdline:
                return True
        return False

    # The kill lands asynchronously; give the tree a moment to go.
    for _ in range(20):
        if not _marker_running():
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("the sandboxed tree survived the exec timeout")

# ---- the home stays closed, whatever PATH and ~/.local/bin hold -------------------


class _Home:
    """A made-up home outside the temp dir with a key, a script and ``.local/bin``; :meth:`boot` builds the
    policy from it as the server does at start (:func:`build_policy`), with the PATH the test names."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.home = base / "home"
        self.root = base / "ws"
        self.key = self.home / ".ssh" / "id_rsa"
        self.script = self.home / "mytool"
        self.bin = self.home / ".local" / "bin"
        for folder in (self.root, self.key.parent, self.bin):
            folder.mkdir(parents=True)
        self.key.write_text("KEYMATERIAL")
        self.script.write_text("#!/bin/sh\necho TOOL-RAN\n")
        self.script.chmod(0o755)
        self._monkeypatch = monkeypatch

    def boot(self, *path: Path, home: Path | None = None, loaded: AppConfig | None = None, **config) -> None:
        self._monkeypatch.setenv("HOME", str(home or self.home))
        self._monkeypatch.setenv("PATH", os.pathsep.join([*map(str, path), "/usr/bin", "/bin"]))
        policy = build_policy(loaded or AppConfig(host="127.0.0.1", port=8123, **config))
        self._monkeypatch.setattr(confine_mod, "_POLICY", policy)


@pytest.fixture
def made_up_home(monkeypatch):
    if _detect_level() is ExecIsolation.UNAVAILABLE:
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    monkeypatch.setattr(confine_mod, "_account_home", lambda: None)  # never the real one
    base = Path(tempfile.mkdtemp(prefix="primer-sbx-home-", dir="/var/tmp")).resolve()
    try:
        yield _Home(base, monkeypatch)
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def _assert_stays_closed(env: _Home, path: Path) -> None:
    command = f"cat {shlex.quote(str(path))}"
    control = await _exec(env, command, privileged=True)
    assert "KEYMATERIAL" in control.output, control.output
    confined = await _exec(env, command)
    assert "KEYMATERIAL" not in confined.output
    assert confined.metadata["exit_code"] != 0


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["the home", "a folder above the home"])
async def test_a_path_entry_does_not_open_the_home(made_up_home, entry) -> None:
    made_up_home.boot(made_up_home.home if entry == "the home" else made_up_home.base)
    await _assert_stays_closed(made_up_home, made_up_home.key)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["the home", "a folder above the home"])
async def test_a_path_entry_in_other_letters_does_not_open_the_home(made_up_home, entry) -> None:
    folder = made_up_home.home if entry == "the home" else made_up_home.base
    other = folder.with_name(folder.name.upper())
    if not other.exists():
        pytest.skip("names are case sensitive here")
    made_up_home.boot(other)
    await _assert_stays_closed(made_up_home, made_up_home.key)


@pytest.mark.asyncio
async def test_two_names_for_one_home_leave_it_closed(made_up_home, monkeypatch) -> None:
    other = made_up_home.home.with_name(made_up_home.home.name.upper())
    if not other.exists():
        pytest.skip("names are case sensitive here")
    monkeypatch.setattr(confine_mod, "_account_home", lambda: made_up_home.home)
    made_up_home.boot(home=other)
    await _assert_stays_closed(made_up_home, made_up_home.key)


@pytest.mark.asyncio
async def test_a_closed_folder_in_the_servers_temp_folder_stays_closed(made_up_home) -> None:
    with tempfile.TemporaryDirectory(prefix="primer-sbx-temp-") as shared:
        primer_home = Path(shared).resolve() / "primer"
        made_up_home.root = primer_home / "workspaces" / "ws-1"
        made_up_home.root.mkdir(parents=True)
        note = primer_home / "note"
        note.write_text("KEYMATERIAL")
        made_up_home.boot(home_dir=str(primer_home))

        made = await _exec(made_up_home, "echo made > here && cat here")

        assert "made" in made.output, made.output
        await _assert_stays_closed(made_up_home, note)


@pytest.mark.asyncio
async def test_a_link_to_a_script_in_the_home_opens_that_file_alone(made_up_home) -> None:
    (made_up_home.bin / "mytool").symlink_to(made_up_home.script)
    made_up_home.boot(made_up_home.bin)
    ran = await _exec(made_up_home, "mytool")
    assert "TOOL-RAN" in ran.output, ran.output
    await _assert_stays_closed(made_up_home, made_up_home.key)


def _program(path: Path, script: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return path


@pytest.mark.asyncio
async def test_a_link_to_a_program_in_a_project_folder_opens_that_file_alone(made_up_home) -> None:
    tool = _program(made_up_home.home / "projects" / "tool" / "mytool", "echo TOOL-RAN")
    beside = tool.parent / ".env"
    beside.write_text("KEYMATERIAL")
    (made_up_home.bin / "mytool").symlink_to(tool)
    made_up_home.boot(made_up_home.bin)

    ran = await _exec(made_up_home, "mytool")

    assert "TOOL-RAN" in ran.output, ran.output
    await _assert_stays_closed(made_up_home, beside)


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", ["projects/tool/bin", ".local/share/mytool/v1"])
async def test_a_program_in_a_folder_of_programs_reads_the_files_beside_it(made_up_home, folder) -> None:
    tool = _program(made_up_home.home / folder / "mytool", 'cat "$(dirname "$(readlink "$0")")/data"')
    (tool.parent / "data").write_text("NEIGHBOUR-READ")
    above = tool.parent.parent / "secret"
    above.write_text("KEYMATERIAL")
    (made_up_home.bin / "mytool").symlink_to(tool)
    made_up_home.boot(made_up_home.bin)

    ran = await _exec(made_up_home, "mytool")

    assert "NEIGHBOUR-READ" in ran.output, ran.output
    await _assert_stays_closed(made_up_home, above)


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", [".ssh", ".local/share/mytool", "projects/tool/bin"])
async def test_a_link_to_a_file_that_is_not_a_program_opens_nothing(made_up_home, folder) -> None:
    linked = made_up_home.home / folder / "notes"
    linked.parent.mkdir(parents=True, exist_ok=True)
    linked.write_text("KEYMATERIAL")
    linked.chmod(0o600)
    (linked.parent / "beside").write_text("KEYMATERIAL")
    (made_up_home.bin / "notes").symlink_to(linked)
    made_up_home.boot(made_up_home.bin)

    await _assert_stays_closed(made_up_home, linked)
    await _assert_stays_closed(made_up_home, linked.parent / "beside")


@pytest.mark.asyncio
async def test_a_home_reached_through_a_link_stays_closed(made_up_home) -> None:
    linked = made_up_home.base / "linked-home"
    linked.symlink_to(made_up_home.home)
    made_up_home.boot(home=linked)
    await _assert_stays_closed(made_up_home, made_up_home.key)


@pytest.mark.asyncio
async def test_a_config_file_reached_through_a_link_stays_closed(made_up_home) -> None:
    kept = made_up_home.base / "kept"
    kept.mkdir()
    (kept / "config.yaml").write_text("KEYMATERIAL")
    (made_up_home.home / ".primer").symlink_to(kept)
    made_up_home.boot()
    await _assert_stays_closed(made_up_home, kept / "config.yaml")


@pytest.mark.asyncio
@pytest.mark.parametrize("unusable", ["/", "/usr", "missing"])
async def test_a_home_that_cannot_be_closed_is_no_refusal_and_the_accounts_stays_closed(
    made_up_home, monkeypatch, unusable
) -> None:
    monkeypatch.setattr(confine_mod, "_account_home", lambda: made_up_home.home)
    home = made_up_home.base / "gone" if unusable == "missing" else Path(unusable)
    made_up_home.boot(made_up_home.home, home=home)  # the account's home is on PATH as well
    await _assert_stays_closed(made_up_home, made_up_home.key)
    ran = await _exec(made_up_home, "echo IT-RAN")
    assert "IT-RAN" in ran.output, ran.output


#: Where a macOS framework build of Python lives (python.org's installer, Homebrew on either chip). Such a build starts
#: through a small launcher that looks up the folder it was started from.
_FRAMEWORK_PLACES = ("/Library/Frameworks/Python.framework/Versions/Current/bin/python3", "/opt/homebrew/bin/python3",
                     "/usr/local/bin/python3")
_BUILDS = ["this python", "a framework python"]


def _python(build: str) -> str:
    if build == "this python":
        return sys.executable
    for name in _FRAMEWORK_PLACES:
        if os.access(name, os.X_OK) and "Python.framework" in os.path.realpath(name):
            return name
    pytest.skip("no framework build of Python (python.org's or Homebrew's) on this machine")


@pytest.mark.asyncio
@pytest.mark.parametrize("build", _BUILDS)
async def test_a_venv_python_deep_in_the_home_starts_and_shows_nothing_beside_it(made_up_home, build) -> None:
    """primer installed in a project folder below the home, venv/bin on PATH, the default workspace folder."""
    home = made_up_home.home
    app, other = home / "dev" / "app", home / "dev" / "not-the-app"
    app.mkdir(parents=True)
    other.mkdir()
    (app / "beside-the-venv").write_text("KEYMATERIAL")
    (other / "secret").write_text("KEYMATERIAL")
    made_up_home.root = home / ".primer" / "workspaces" / "ws-1"
    made_up_home.root.mkdir(parents=True)
    subprocess.run([_python(build), "-I", "-m", "venv", "--without-pip", str(app / ".venv")], check=True)
    made_up_home.boot(app / ".venv" / "bin")

    ran = await _exec(made_up_home, "python -c \"print('PY-' + 'RAN')\"")

    assert "PY-RAN" in ran.output, ran.output
    await _assert_stays_closed(made_up_home, app / "beside-the-venv")
    await _assert_stays_closed(made_up_home, other / "secret")
    # The folders above the venv are seen, not listed (on Linux they show only what is mounted in them).
    for folder, hidden in ((app, "beside-the-venv"), (home / "dev", "not-the-app"), (home, ".ssh")):
        listing = f"ls -A {shlex.quote(str(folder))}"
        control = await _exec(made_up_home, listing, privileged=True)
        assert hidden in control.output, control.output
        listed = await _exec(made_up_home, listing)
        assert hidden not in listed.output, listed.output
        assert sys.platform != "darwin" or listed.metadata["exit_code"] != 0, listed.output


@pytest.mark.asyncio
@pytest.mark.parametrize("build", _BUILDS)
async def test_a_home_of_its_own_still_closes_the_accounts_home(made_up_home, monkeypatch, build) -> None:
    """A second instance: its HOME and its workspace lie below the account's home, whose tools keep working."""
    account = made_up_home.base
    key, script, venv = account / "account-key", account / "mytool", account / "venv"
    tool_bin = account / ".local" / "bin"
    tool_bin.mkdir(parents=True)
    key.write_text("KEYMATERIAL")
    script.write_text("#!/bin/sh\necho TOOL-RAN\n")
    script.chmod(0o755)
    (tool_bin / "mytool").symlink_to(script)
    subprocess.run([_python(build), "-I", "-m", "venv", "--without-pip", str(venv)], check=True)
    monkeypatch.setattr(confine_mod, "_account_home", lambda: account)
    made_up_home.boot(venv / "bin", tool_bin, account)  # the account's home itself is on PATH too

    ran = await _exec(made_up_home, "python -c \"print('PY-' + 'RAN')\" && mytool")

    assert "PY-RAN" in ran.output and "TOOL-RAN" in ran.output, ran.output
    await _assert_stays_closed(made_up_home, key)


@pytest.mark.asyncio
async def test_a_primer_home_outside_the_home_is_closed_around_the_workspace(made_up_home) -> None:
    primer_home = made_up_home.base / "primer"
    made_up_home.root = primer_home / "workspaces" / "ws-1"
    made_up_home.root.mkdir(parents=True)
    note = primer_home / "cache" / "note"
    note.parent.mkdir()
    note.write_text("KEYMATERIAL")
    made_up_home.boot(primer_home, home_dir=str(primer_home))

    made = await _exec(made_up_home, "echo made > here && cat here")

    assert "made" in made.output, made.output
    await _assert_stays_closed(made_up_home, note)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", ["HOME", "the account's home", "primer's home"])
async def test_a_workspace_below_a_closed_folder_can_be_entered(made_up_home, monkeypatch, closed) -> None:
    outer = made_up_home.base / "outer"
    made_up_home.root = outer / "workspaces" / "ws-1"
    made_up_home.root.mkdir(parents=True)
    (outer / "beside").write_text("KEYMATERIAL")
    if closed == "the account's home":
        monkeypatch.setattr(confine_mod, "_account_home", lambda: outer)
    made_up_home.boot(
        home=outer if closed == "HOME" else None,
        **({"home_dir": str(outer)} if closed == "primer's home" else {}),
    )

    done = await _exec(made_up_home, "mkdir sub && cd sub && git init -q . && echo entered-$((1+1))")

    assert "entered-2" in done.output, done.output
    listed = await _exec(made_up_home, f"ls {shlex.quote(str(outer))}")
    assert "beside" not in listed.output, listed.output
    await _assert_stays_closed(made_up_home, outer / "beside")


@pytest.mark.asyncio
async def test_a_config_file_in_a_folder_that_is_opened_again_stays_closed(made_up_home, monkeypatch) -> None:
    tools = made_up_home.home / "tools"
    tools.mkdir()
    path = tools / "primer.toml"
    path.write_text("# KEYMATERIAL\n")
    monkeypatch.setenv("PRIMER_CONFIG_PATH", str(path))
    made_up_home.boot(tools, loaded=AppConfig())
    await _assert_stays_closed(made_up_home, path)


@pytest.mark.asyncio
@pytest.mark.parametrize("given", ["--config", "PRIMER_CONFIG_PATH"])
async def test_the_config_file_the_server_read_is_closed(made_up_home, monkeypatch, given) -> None:
    kept = made_up_home.base / "etc"
    kept.mkdir()
    (kept / "beside").write_text("BESIDE")
    path = kept / ("primer.yaml" if given == "--config" else "primer.toml")
    path.write_text("# KEYMATERIAL\n")
    if given == "--config":
        config = cli._load_config(path, RuntimeMode.API)
    else:
        monkeypatch.setenv("PRIMER_CONFIG_PATH", str(path))
        config = AppConfig()
    made_up_home.boot(loaded=config)

    await _assert_stays_closed(made_up_home, path)
    beside = await _exec(made_up_home, f"cat {shlex.quote(str(kept / 'beside'))}")
    assert "BESIDE" in beside.output, beside.output


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
async def test_a_database_outside_the_home_is_closed_with_its_journals(made_up_home, suffix) -> None:
    data = made_up_home.base / "data"
    data.mkdir()
    (data / f"store.sqlite{suffix}").write_text("KEYMATERIAL")
    (data / "beside").write_text("BESIDE")
    db = StorageProviderConfig(provider=StorageProviderType.SQLITE, config=SqliteConfig(path=data / "store.sqlite"))
    made_up_home.boot(db=db)
    await _assert_stays_closed(made_up_home, data / f"store.sqlite{suffix}")
    beside = await _exec(made_up_home, f"cat {shlex.quote(str(data / 'beside'))}")
    assert "BESIDE" in beside.output, beside.output  # the other files of the set may not exist yet
