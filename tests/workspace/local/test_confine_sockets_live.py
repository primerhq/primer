"""A confined command reaches its own Unix sockets and name lookup, and no other socket.

Real sandbox, the policy from ``build_policy`` over a fake home, the commands
through the exec tool, the terminal and an init command. Every refused case has
its control: the same command in a privileged (unsandboxed) workspace gets the
answer. Only sockets made here are used.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

import primer.workspace.local.confine as confine_mod
from primer.api.config import AppConfig
from primer.model.except_ import BadRequestError
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.local.confine import ExecIsolation, build_policy
from primer.workspace.local.pty_host import LocalPtySession
from primer.workspace.local.tools.exec_ import Exec, ExecArgs

_DARWIN = sys.platform == "darwin"
mac_only = pytest.mark.skipif(not _DARWIN, reason="the shared temp folder stays visible on macOS only")

_CLIENT = (
    "import socket,sys; s=socket.socket(socket.AF_UNIX); s.settimeout(5); "
    "s.connect(sys.argv[1]); print('answer', s.recv(2).decode())"
)
_SERVE_OWN = """
import socket, threading
s = socket.socket(socket.AF_UNIX); s.bind("own.sock"); s.listen(1)
def answer():
    k, _ = s.accept(); k.sendall(b"OK"); k.close()
threading.Thread(target=answer, daemon=True).start()
c = socket.socket(socket.AF_UNIX); c.settimeout(5); c.connect("own.sock"); print("answer", c.recv(2).decode())
"""
_MANAGER = """
import multiprocessing
if __name__ == "__main__":
    with multiprocessing.get_context("spawn").Manager() as manager:
        shared = manager.dict()
        shared["answer"] = "OK"
        print("answer", shared["answer"])
"""


def _client(path: str | Path) -> str:
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(_CLIENT)} {shlex.quote(str(path))}"


class _Listener:
    """A socket that answers ``OK`` to whoever connects."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._sock = socket.socket(socket.AF_UNIX)
        self._sock.bind(str(path))
        self._sock.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                conn.sendall(b"OK")

    def close(self) -> None:
        self._sock.close()
        self.path.unlink(missing_ok=True)


def _template(*, privileged: bool = False) -> WorkspaceTemplate:
    return WorkspaceTemplate(
        description="socket probe",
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


class _Env:
    def __init__(self, base: Path, shared: Path) -> None:
        self.base = base
        self.home = base / "home"
        self.root = base / "ws"
        #: In the server's shared temp folder (the macOS sandbox may write there).
        self.shared = shared
        self.home.mkdir()
        self.root.mkdir()
        self.listeners: list[_Listener] = []

    def listen(self, path: Path) -> Path:
        self.listeners.append(_Listener(path))
        return path

    def outside(self) -> Path:
        """Outside the home and the workspace. On Linux the sandbox hides ``/run``, ``/tmp`` and the home
        only (a stated limit), so the socket goes in the shared temp folder there."""
        return (self.base if _DARWIN else self.shared) / "out.sock"

    async def run(self, command: str, *, privileged: bool = False, root: Path | None = None) -> tuple[int, str]:
        tool = Exec(root or self.root, template=_template(privileged=privileged))
        result = await tool.execute(
            ExecArgs(command=command, description="socket probe", timeout_ms=60_000), _ctx(),
        )
        return result.metadata["exit_code"], result.output


@pytest.fixture
def env(monkeypatch):
    # /var/tmp: outside the temp folder, outside the real home, and short enough for socket paths.
    base = Path(tempfile.mkdtemp(prefix="psk-", dir="/var/tmp")).resolve()
    shared = Path(tempfile.mkdtemp(prefix="psk-")).resolve()
    live = _Env(base, shared)
    monkeypatch.setattr(confine_mod, "_account_home", lambda: None)  # this world has one home
    monkeypatch.setenv("HOME", str(live.home))
    policy = build_policy(AppConfig(host="127.0.0.1", port=8123))
    if policy.level is ExecIsolation.UNAVAILABLE:
        shutil.rmtree(base, ignore_errors=True)
        shutil.rmtree(shared, ignore_errors=True)
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    monkeypatch.setattr(confine_mod, "_POLICY", policy)
    try:
        yield live
    finally:
        for listener in live.listeners:
            listener.close()
        # The short links to temp folders live outside the test's folders.
        for made in [*base.rglob(".tmp"), *shared.rglob(".tmp")]:
            confine_mod.discard_workspace_temp(made.parent)
        shutil.rmtree(base, ignore_errors=True)
        shutil.rmtree(shared, ignore_errors=True)


async def _assert_refused(env: _Env, command: str) -> None:
    code, output = await env.run(command, privileged=True)
    assert code == 0 and "answer OK" in output, f"the control got no answer: {output!r}"
    code, output = await env.run(command)
    assert code != 0 and "answer OK" not in output, f"a confined command was answered: {output!r}"


@pytest.mark.parametrize("where", ["home", "outside"])
async def test_a_socket_outside_the_workspace_is_out_of_reach(env, where) -> None:
    path = env.listen(env.home / "run" / "engine.sock" if where == "home" else env.outside())

    await _assert_refused(env, _client(path))


async def test_a_link_in_the_workspace_does_not_open_an_outside_socket(env) -> None:
    path = env.listen(env.outside())

    await _assert_refused(env, f"ln -sfn {shlex.quote(str(path))} link.sock && {_client('link.sock')}")


async def test_a_command_serves_and_reaches_its_own_socket(env) -> None:
    (env.root / "serve.py").write_text(_SERVE_OWN)

    code, output = await env.run(f"rm -f own.sock && {shlex.quote(sys.executable)} serve.py")

    assert code == 0 and "answer OK" in output, output


@pytest.mark.parametrize("depth", ["short", "long"])
async def test_multiprocessing_works_at_any_workspace_depth(env, depth) -> None:
    """Its sockets go in TMPDIR, and a socket path holds 103 bytes on macOS."""
    root = env.root if depth == "short" else env.base / ("deep-workspace-" * 4) / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "manager.py").write_text(_MANAGER)

    code, output = await env.run(f"{shlex.quote(sys.executable)} manager.py", root=root)

    assert code == 0 and "answer OK" in output, output


async def test_the_temp_folder_belongs_to_the_workspace(env) -> None:
    name = f"probe-{os.getpid()}"
    code, output = await env.run(f'echo kept > "$TMPDIR/{name}"')
    assert code == 0, output

    code, output = await env.run(f'cat "$TMPDIR/{name}"')

    assert code == 0 and "kept" in output, output
    assert not (Path(tempfile.gettempdir()) / name).exists(), "the file landed in the shared temp folder"


async def test_name_lookup_and_https_still_work(env) -> None:
    command = (
        f"{shlex.quote(sys.executable)} -c "
        "\"import socket; socket.getaddrinfo('pypi.org', 443)\" && "
        "curl -sS -m 20 -o /dev/null -w 'status %{http_code}' https://pypi.org/simple/six/"
    )
    code, output = await env.run(command, privileged=True)
    if code != 0:
        pytest.skip(f"no network for the control: {output}")

    code, output = await env.run(command)

    assert code == 0 and "status 200" in output, output


@mac_only
async def test_mktemp_and_cleaning_up_after_it_still_work(env) -> None:
    """Outside the sandbox macOS ``mktemp`` ignores TMPDIR. Inside, the system's temp folder lookup is refused, so it
    uses the workspace's, where a command may remove what it made."""
    command = (
        'f=$(mktemp) && rm "$f" && d=$(mktemp -d) && case "$d" in "$TMPDIR"/*) ;; *) exit 9 ;; esac '
        '&& mkdir -p "$d/a/b" && touch "$d/f" "$d/a/g" "$d/a/b/h" '
        '&& mv "$d/a" "$d/c" && rm -rf "$d" && test ! -e "$d" '
        '&& t=$(mktemp -d -t build) && mkdir "$t/s" && touch "$t/s/x" && rm -rf "$t" && test ! -e "$t" && echo done'
    )

    code, output = await env.run(command)

    assert code == 0 and "done" in output, output


_SWAP = (
    "import ctypes,sys; libc=ctypes.CDLL(None); "
    "sys.exit(0 if libc.renamex_np(sys.argv[1].encode(), sys.argv[2].encode(), 2) == 0 else 1)"
)


def _other_programs_socket(env: _Env, what: str, tag: str) -> tuple[Path, str]:
    """A socket another program keeps in the shared temp folder: the path a command would have to move to take it,
    and the socket's name below that path."""
    if what == "socket":
        return env.listen(env.shared / f"{tag}.sock"), ""
    # A folder directly in the shared temp folder, under the names programs use: an agent's, and one shaped like
    # mktemp's, which is also how macOS names some service folders. No name is an exception.
    name = {
        "folder": f"psk{tag}{os.getpid()}",
        "ssh-folder": f"ssh-{os.getpid() % 10**9:09d}{tag}",
        "mktemp-shaped": f"com.apple.{tag}{os.getpid()}.aB3dE9fG1h",
    }[what]
    return env.listen(Path(tempfile.gettempdir()).resolve() / name / "s.sock").parent, "/s.sock"


def _remove(paths: list[Path]) -> None:
    for path in paths:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


@mac_only
@pytest.mark.parametrize("to", ["workspace", "tmp", "home", "mktemp-name"])
@pytest.mark.parametrize("what", ["socket", "folder", "ssh-folder", "mktemp-shaped"])
async def test_a_socket_in_the_shared_temp_folder_cannot_be_moved(env, what, to) -> None:
    """Out of the shared temp folder, or renamed there to something a command may move: once it is elsewhere it would
    be an allowed socket, so it must not get there."""
    made: list[Path] = []

    def attempt(tag: str) -> str:
        source, below = _other_programs_socket(env, what, tag)
        made.append(source)
        target = {"workspace": tag, "tmp": f".tmp/tmp/{tag}", "home": f".tmp/home/{tag}", "mktemp-name": tag}[to]
        steps = ["mkdir -p .tmp/tmp .tmp/home"]
        if to == "mktemp-name":
            renamed = Path(tempfile.gettempdir()).resolve() / f"psk{tag}{os.getpid()}.Zz3dE9fG1h"
            made.append(renamed)
            steps.append(f"mv {shlex.quote(str(source))} {shlex.quote(str(renamed))}")
            source = renamed
        steps += [f"mv {shlex.quote(str(source))} {target}", _client(target + below)]
        return " && ".join(steps)

    try:
        code, output = await env.run(attempt("c"), privileged=True)
        assert code == 0 and "answer OK" in output, f"the control got no answer: {output!r}"

        code, output = await env.run(attempt("p"))

        assert code != 0 and "answer OK" not in output, f"a confined command was answered: {output!r}"
    finally:
        _remove(made)


@mac_only
@pytest.mark.parametrize("how", ["swap", "hard-link"])
async def test_no_other_call_brings_a_shared_temp_socket_in(env, how) -> None:
    made: list[Path] = []

    def attempt(tag: str) -> str:
        if how == "hard-link":
            source, _ = _other_programs_socket(env, "socket", tag)
            return f"ln {shlex.quote(str(source))} {tag}.sock && {_client(tag + '.sock')}"
        source, below = _other_programs_socket(env, "folder", tag)
        made.append(source)
        swap = f"{shlex.quote(sys.executable)} -c {shlex.quote(_SWAP)} {shlex.quote(str(source))} {tag}"
        return f"mkdir {tag} && {swap} && {_client(tag + below)}"

    try:
        code, output = await env.run(attempt("c"), privileged=True)
        assert code == 0 and "answer OK" in output, f"the control got no answer: {output!r}"

        code, output = await env.run(attempt("p"))

        assert code != 0 and "answer OK" not in output, f"a confined command was answered: {output!r}"
    finally:
        _remove(made)


@mac_only
async def test_a_workspace_inside_the_shared_temp_folder_keeps_its_own_files_movable(env) -> None:
    root = env.shared / "ws"
    root.mkdir()
    (root / "serve.py").write_text(_SERVE_OWN)

    code, output = await env.run(
        f"mkdir -p a/b && mv a/b a/c && rm -rf a && {shlex.quote(sys.executable)} serve.py && rm own.sock", root=root,
    )

    assert code == 0 and "answer OK" in output, output


@mac_only
async def test_a_command_cannot_change_the_links_to_the_temp_folders(env, monkeypatch) -> None:
    """A server without a TMPDIR of its own has ``/private/tmp``, which a command may write."""
    monkeypatch.setattr(tempfile, "tempdir", "/private/tmp")
    root = env.base / ("deep-workspace-" * 4) / "ws"
    root.mkdir(parents=True)
    code, output = await env.run("true", root=root)
    assert code == 0, output
    [link] = confine_mod.workspace_temp_paths(root)
    try:
        code, output = await env.run(f"rm {link} && ln -s /var/tmp {link}", root=root)

        assert code != 0, output
        assert os.readlink(link) == str(root / ".tmp" / "tmp")
    finally:
        confine_mod.discard_workspace_temp(root)


async def _terminal(env: _Env, command: str, *, privileged: bool) -> str:
    session = LocalPtySession(
        root=env.root, template=_template(privileged=privileged), cmd=["/bin/sh", "-c", command],
    )
    await session.start()
    chunks = bytearray()

    async def drain() -> None:
        async for chunk in session.output():
            chunks.extend(chunk)

    try:
        await asyncio.wait_for(drain(), timeout=30)
    finally:
        await session.close()
    return chunks.decode(errors="replace")


async def test_the_terminal_is_held_to_the_same(env) -> None:
    command = _client(env.listen(env.outside()))
    assert "answer OK" in await _terminal(env, command, privileged=True), "the control got no answer"

    assert "answer OK" not in await _terminal(env, command, privileged=False)


async def test_an_init_command_is_held_to_the_same(env) -> None:
    command = _client(env.listen(env.outside()))
    backend = LocalWorkspaceBackend(env.base / "provider")
    await backend._run_init_command(env.root, command, {}, template=_template(privileged=True))

    with pytest.raises(BadRequestError, match="init command failed"):
        await backend._run_init_command(env.root, command, {}, template=_template())


async def test_destroying_a_workspace_removes_what_was_made_for_its_temp_folder(env) -> None:
    deep = env.base / ("provider-with-a-long-name-" * 3)
    backend = LocalWorkspaceBackend(deep)
    await backend.initialize()
    root = backend.root / "ws-probe"
    root.mkdir()
    code, output = await env.run('touch "$TMPDIR/x"', root=root)
    assert code == 0, output
    made = confine_mod.workspace_temp_paths(root)
    assert made and all(os.path.lexists(p) for p in made), made

    await backend.destroy("ws-probe")

    assert not root.exists()
    assert not any(os.path.lexists(p) for p in made), f"left behind: {made}"
