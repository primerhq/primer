"""The shim: one JSON round trip, limits set before any user code runs.

These run the real interpreter the runner will use, because the properties
under test (primer's packages being unreachable, limits being irreversible)
are properties of the process, not of any Python object.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile

import pytest

from primer.toolset.python_runner._shim import SHIM_SOURCE

MODULE = '''
def greet(name: str) -> str:
    return "hello " + name

def boom(x: str) -> str:
    raise ValueError("nope")

def unserialisable(x: str):
    return object()

def ask(question: str, ctx=None):
    return ask_user(question)
'''


def _run(request: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-c", SHIM_SOURCE],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _req(fn: str, args: dict, **extra) -> dict:
    base = {
        "module": MODULE,
        "fn": fn,
        "phase": "call",
        "args": args,
        "ctx": {"tool_call_id": "tc-1", "session_id": "s-1"},
        "limits": {"cpu_seconds": 5, "address_space_bytes": 512 * 1024 * 1024},
    }
    base.update(extra)
    return base


def test_a_plain_call_returns_its_value() -> None:
    assert _run(_req("greet", {"name": "ada"})) == {"ok": True, "value": "hello ada"}


def test_an_exception_becomes_a_structured_error() -> None:
    out = _run(_req("boom", {"x": "1"}))
    assert out["ok"] is False
    assert out["error"]["type"] == "ValueError"
    assert "nope" in out["error"]["message"]
    assert out["error"]["traceback"]


def test_a_non_serialisable_return_is_an_error_not_a_crash() -> None:
    out = _run(_req("unserialisable", {"x": "1"}))
    assert out["ok"] is False
    assert "serialis" in out["error"]["message"].lower()


def test_ask_user_returns_a_yield_request_not_a_value() -> None:
    out = _run(_req("ask", {"question": "ship it?"}))
    assert out["ok"] is True
    assert out["yield"]["kind"] == "ask_user"
    assert out["yield"]["params"]["question"] == "ship it?"


def test_ctx_is_injected_only_when_declared() -> None:
    mod = (
        "def with_ctx(a: str, ctx=None):\n"
        "    return ctx['session_id']\n"
        "def without_ctx(a: str):\n"
        "    return 'no ctx'\n"
    )
    assert _run(_req("with_ctx", {"a": "1"}) | {"module": mod})["value"] == "s-1"
    assert _run(_req("without_ctx", {"a": "1"}) | {"module": mod})["value"] == "no ctx"


def test_the_shim_cannot_import_primer() -> None:
    # -I -S with no PYTHONPATH: primer's site-packages must be off sys.path.
    # Without this a tool could `import primer.storage` and reach the database
    # with ambient credentials, which no rlimit or syscall filter would stop.
    mod = "def probe(x: str) -> str:\n    import primer\n    return 'reached'\n"
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["ok"] is False
    assert out["error"]["type"] in {"ModuleNotFoundError", "ImportError"}


def test_limits_are_set_with_soft_equal_to_hard() -> None:
    # A soft-only limit is decorative: user code could raise it back to the
    # hard value with one setrlimit call.
    mod = (
        "import resource\n"
        "def probe(x: str) -> list:\n"
        "    return list(resource.getrlimit(resource.RLIMIT_CPU))\n"
    )
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["value"][0] == out["value"][1] == 5


def test_a_tool_cannot_raise_its_own_limits() -> None:
    mod = (
        "import resource\n"
        "def probe(x: str) -> str:\n"
        "    try:\n"
        "        resource.setrlimit(resource.RLIMIT_CPU, (600, 600))\n"
        "        return 'raised'\n"
        "    except (ValueError, OSError):\n"
        "        return 'refused'\n"
    )
    assert _run(_req("probe", {"x": "1"}) | {"module": mod})["value"] == "refused"


def test_an_unknown_function_is_an_error() -> None:
    out = _run(_req("nope", {}))
    assert out["ok"] is False
    assert "nope" in out["error"]["message"]


def test_a_module_that_fails_to_load_is_an_error_not_a_crash() -> None:
    mod = "raise RuntimeError('bad module')\n"
    out = _run(_req("anything", {}) | {"module": mod})
    assert out["ok"] is False
    assert "failed to load" in out["error"]["message"]


def test_the_resume_phase_passes_payload_and_meta() -> None:
    mod = (
        "def r(payload: dict, meta: dict) -> str:\n"
        "    return payload['response'] + '/' + str(meta['n'])\n"
    )
    out = _run(
        _req("r", {})
        | {"module": mod, "phase": "resume", "payload": {"response": "yes"},
           "meta": {"n": 7}}
    )
    assert out["value"] == "yes/7"


ASYNC = "import asyncio\nasync def slow(a: str) -> str:\n    return await asyncio.to_thread('async '.__add__, a)\n"


def test_an_async_tool_is_awaited() -> None:
    """A thread wakes the event loop over a pair of sockets, which the filter must leave usable."""
    out = _run(_req("slow", {"a": "x"}) | {"module": ASYNC})
    assert out == {"ok": True, "value": "async x"}


# ---------------------------------------------------------------------------
# seccomp: the syscall filter, where the host has libseccomp
# ---------------------------------------------------------------------------


def _seccomp_available() -> bool:
    import ctypes.util

    return bool(ctypes.util.find_library("seccomp"))


SECCOMP_ONLY = pytest.mark.skipif(
    not _seccomp_available(), reason="libseccomp not present on this host"
)


@SECCOMP_ONLY
def test_the_code_opens_no_connection_itself() -> None:
    # socket() with a network family is refused at creation, so the tool
    # cannot even hold an fd to connect with.
    mod = (
        "import socket\n"
        "def probe(x: str) -> str:\n"
        "    try:\n"
        "        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "    except PermissionError:\n"
        "        return 'blocked'\n"
        "    s.close()\n"
        "    try:\n"
        "        s.settimeout(2)\n"
        "        s.connect(('192.0.2.1', 80))\n"
        "        return 'connected'\n"
        "    except PermissionError:\n"
        "        return 'blocked'\n"
        "    except OSError as exc:\n"
        "        return 'other:' + type(exc).__name__\n"
    )
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["value"] == "blocked"


@SECCOMP_ONLY
def test_creating_a_unix_socket_is_allowed_so_async_tools_work() -> None:
    # AF_UNIX stays allowed: asyncio builds its event loop self-pipe from a
    # socketpair, and local pairs carry no network bytes.
    mod = (
        "import socket\n"
        "def probe(x: str) -> str:\n"
        "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "    s.close()\n"
        "    return 'created'\n"
    )
    assert _run(_req("probe", {"x": "1"}) | {"module": mod})["value"] == "created"


@SECCOMP_ONLY
def test_named_bypass_syscalls_are_refused() -> None:
    # The 2026-11-23 named bypasses (5.10): sendmmsg/recvmmsg move bytes
    # without the denied sendto/sendmsg family, and io_uring does too. All
    # must answer EPERM (errno 1) from the filter, not run.
    mod = (
        "import ctypes, socket\n"
        "def probe(x: str) -> str:\n"
        "    out = []\n"
        "    libc = ctypes.CDLL(None, use_errno=True)\n"
        "    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)\n"
        "    fd = s.fileno()\n"
        "    null = ctypes.c_void_p(0)\n"
        "    # The filter judges the syscall before the kernel touches its\n"
        "    # arguments, so the (uninitialised) pointer values are irrelevant.\n"
        "    # A ctypes call never raises: a refused syscall returns -1 with errno set.\n"
        "    for name in ('sendmmsg', 'recvmmsg'):\n"
        "        rc = getattr(libc, name)(fd, null, 0, 0)\n"
        "        out.append(name + ':' + (str(ctypes.get_errno()) if rc == -1 else 'allowed'))\n"
        "    return '/'.join(out)\n"
    )
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["value"] == "sendmmsg:1/recvmmsg:1", out


@SECCOMP_ONLY
def test_a_network_socket_cannot_be_created_or_written() -> None:
    # The deeper half of 5.10: read/write on a socket fd works on whatever fd
    # the tool holds, so a network fd must not exist at all. AF_INET creation
    # is refused, and the tool cannot fall back to writing a bound socket.
    mod = (
        "import socket\n"
        "def probe(x: str) -> str:\n"
        "    try:\n"
        "        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
        "        return 'created'\n"
        "    except PermissionError:\n"
        "        return 'blocked'\n"
    )
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["value"] == "blocked"


@SECCOMP_ONLY
def test_a_tool_sends_to_its_own_pair_and_to_no_address() -> None:
    mod = (
        "import socket\n"
        "def probe(x: str) -> str:\n"
        "    a, b = socket.socketpair()\n"
        "    a.send(b'own')\n"
        "    out = [b.recv(3).decode()]\n"
        "    try:\n"
        "        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM).sendto(b'x', x)\n"
        "        out.append('sent')\n"
        "    except PermissionError:\n"
        "        out.append('blocked')\n"
        "    return '/'.join(out)\n"
    )
    # Control first: the address takes a message from this process. The path is short enough for AF_UNIX.
    with tempfile.TemporaryDirectory(prefix="psk-") as folder, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        path = os.path.join(folder, "s")
        server.bind(path)
        control_ns: dict = {}
        exec(compile(mod, "<control>", "exec"), control_ns)
        assert control_ns["probe"](path) == "own/sent"
        out = _run(_req("probe", {"x": path}) | {"module": mod})
    assert out["value"] == "own/blocked", out


@SECCOMP_ONLY
def test_a_tool_reaches_no_local_socket() -> None:
    # Control first: the socket answers this process. The path is short enough for AF_UNIX.
    with tempfile.TemporaryDirectory(prefix="psk-") as folder:
        path = os.path.join(folder, "s")
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
            server.listen(4)
            with socket.socket(socket.AF_UNIX) as control:
                control.connect(path)
            mod = (
                "import socket\n"
                "def probe(x: str) -> str:\n"
                "    try:\n"
                "        socket.socket(socket.AF_UNIX).connect(x)\n"
                "        return 'connected'\n"
                "    except PermissionError:\n"
                "        return 'blocked'\n"
            )
            out = _run(_req("probe", {"x": path}) | {"module": mod})
    assert out["value"] == "blocked", out


@SECCOMP_ONLY
def test_a_process_clone_is_refused_and_a_thread_still_starts() -> None:
    # The clone rule refuses a clone without CLONE_THREAD (a new process) and lets a thread through. execve is
    # refused separately, so a subprocess test passes even with a clone rule that refuses nothing: os.fork() is
    # the probe that only the clone rule can stop.
    mod = (
        "import os, threading\n"
        "def probe(x: str) -> str:\n"
        "    t = threading.Thread(target=lambda: None)\n"
        "    t.start()\n"
        "    t.join()\n"
        "    try:\n"
        "        pid = os.fork()\n"
        "    except OSError:\n"
        "        return 'thread-ok-fork-refused'\n"
        "    if pid == 0:\n"
        "        os._exit(0)\n"
        "    os.waitpid(pid, 0)\n"
        "    return 'forked'\n"
    )
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["value"] == "thread-ok-fork-refused", out


@SECCOMP_ONLY
def test_a_tool_signals_and_limits_itself_and_no_other_process() -> None:
    control = "import os, resource, sys; pid = os.getppid(); os.kill(pid, 0); resource.prlimit(pid, resource.RLIMIT_CORE)"
    subprocess.run([sys.executable, "-c", control], check=True, timeout=60)
    mod = (
        "import os, resource, signal, threading\n"
        "def probe(x: str) -> str:\n"
        "    out = []\n"
        "    for act in (lambda: os.kill(os.getpid(), 0),\n"
        "                lambda: signal.pthread_kill(threading.get_ident(), 0),\n"
        "                lambda: resource.prlimit(0, resource.RLIMIT_CORE),\n"
        "                lambda: os.kill(int(x), 0),\n"
        "                lambda: os.kill(-1, 0),\n"
        "                lambda: resource.prlimit(int(x), resource.RLIMIT_CORE)):\n"
        "        try:\n"
        "            act()\n"
        "            out.append('done')\n"
        "        except PermissionError:\n"
        "            out.append('refused')\n"
        "    return '/'.join(out)\n"
    )
    out = _run(_req("probe", {"x": str(os.getpid())}) | {"module": mod})
    assert out["value"] == "done/done/done/refused/refused/refused", out


@SECCOMP_ONLY
def test_the_kernel_signals_nobody_for_a_tool() -> None:
    """Who hears about a pipe or a socket is a setting of it. The flags of the same pipe stay the tool's to set."""
    mod = (
        "import fcntl, os, socket, struct\n"
        "def probe(x: str) -> str:\n"
        "    r, w = os.pipe()\n"
        "    a, b = socket.socketpair()\n"
        "    me = os.getpid()\n"
        "    out = []\n"
        "    for act in (lambda: fcntl.fcntl(r, fcntl.F_SETFL, os.O_NONBLOCK), lambda: fcntl.fcntl(r, fcntl.F_SETOWN, me),\n"
        "                lambda: fcntl.fcntl(r, fcntl.F_SETSIG, 0), lambda: fcntl.fcntl(r, 15, struct.pack('ii', 1, me)),\n"
        "                lambda: fcntl.ioctl(a, 0x8901, struct.pack('i', me)), lambda: fcntl.ioctl(a, 0x8902, struct.pack('i', me))):\n"
        "        try:\n"
        "            act()\n"
        "            out.append('done')\n"
        "        except PermissionError:\n"
        "            out.append('refused')\n"
        "    return '/'.join(out)\n"
    )
    control_ns: dict = {}
    exec(compile(mod, "<control>", "exec"), control_ns)
    assert control_ns["probe"]("") == "/".join(["done"] * 6)
    out = _run(_req("probe", {"x": ""}) | {"module": mod})
    assert out["value"] == "/".join(["done", *["refused"] * 5]), out


@SECCOMP_ONLY
def test_a_tool_changes_no_file_that_it_may_only_read(tmp_path) -> None:
    """Without Landlock here, so that the filter alone is judged. A copy, which sets a mode and a time, still works, and so
    does a new empty file, which starts with a time of "now"."""
    kept = tmp_path / "kept"
    kept.write_text("kept")
    kept.chmod(0o640)
    os.setxattr(kept, "user.a", b"a")
    os.utime(kept, (1, 1))
    mod = (
        "import os, pathlib, shutil\n"
        "def probe(x: str) -> str:\n"
        "    fd = os.open(x, os.O_RDONLY)\n"
        "    for act in (os.chmod, os.utime):\n"
        "        act(x, 0o600 if act is os.chmod else (2, 2))\n"
        "        act(fd, 0o600 if act is os.chmod else (2, 2))\n"
        "    shutil.copy2(x, x + '-copy')\n"
        "    pathlib.Path(x + '-new').touch()\n"
        "    out = []\n"
        "    for act in (lambda: os.chown(x, -1, -1), lambda: os.chown(fd, -1, -1), lambda: os.truncate(x, 4),\n"
        "                lambda: os.setxattr(x, 'user.a', b'b'), lambda: os.setxattr(fd, 'user.a', b'b'),\n"
        "                lambda: os.removexattr(x, 'user.a'), lambda: os.setxattr(fd, 'user.b', b'b'),\n"
        "                lambda: os.removexattr(fd, 'user.b'), lambda: os.utime(x), lambda: os.utime(fd),\n"
        "                lambda: os.open(x, os.O_RDONLY | os.O_TRUNC), lambda: os.open(x, 3 | os.O_TRUNC)):\n"
        "        try:\n"
        "            act()\n"
        "            out.append('done')\n"
        "        except PermissionError:\n"
        "            out.append('refused')\n"
        "    return '/'.join(out)\n"
    )
    out = _run(_req("probe", {"x": str(kept)}) | {"module": mod})
    assert out["value"] == "/".join(["refused"] * 12), out
    assert kept.read_text() == "kept" and os.getxattr(kept, "user.a") == b"a"
    assert (kept.stat().st_mode & 0o777, kept.stat().st_mtime) == (0o640, 1)
    assert (tmp_path / "kept-copy").read_text() == "kept" and (tmp_path / "kept-new").read_text() == ""

    control_ns: dict = {}                          # the same calls from here do change it
    exec(compile(mod, "<control>", "exec"), control_ns)
    assert control_ns["probe"](str(kept)) == "/".join(["done"] * 12)
    assert kept.read_text() == "" and kept.stat().st_mode & 0o777 == 0o600


@SECCOMP_ONLY
def test_spawning_a_subprocess_is_blocked() -> None:
    mod = (
        "import subprocess\n"
        "def probe(x: str) -> str:\n"
        "    try:\n"
        "        subprocess.run(['/bin/true'])\n"
        "        return 'spawned'\n"
        "    except Exception:\n"
        "        return 'blocked'\n"
    )
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["value"] == "blocked"


@SECCOMP_ONLY
def test_ordinary_work_still_runs_under_the_filter() -> None:
    # A default-deny filter would have to enumerate everything CPython needs;
    # this asserts the deny-list approach has not broken normal execution.
    mod = (
        "import json, math, re\n"
        "def probe(x: str) -> str:\n"
        "    data = json.dumps({'v': math.sqrt(16)})\n"
        "    return re.sub(r'\\\\s+', '', data)\n"
    )
    out = _run(_req("probe", {"x": "1"}) | {"module": mod})
    assert out["ok"] is True
    assert "4.0" in out["value"]
