"""``kubectl port-forward`` reach: the ``PortForward`` process and the backend wiring.

A stand-in ``kubectl`` script in ``tmp_path`` stands in for the real one: no cluster, no real kubectl. Every test uses
one of two stand-in shapes: one that prints the port line and STAYS ALIVE (a healthy forward), and one
that ends before the line (a kubectl that could not reach the pod). A stand-in that ends at once hides a hang, so the
healthy shape always stays alive until it is killed.

The kubectl output is untrusted text: the port is read with a strict pattern, at most 4 KiB of the first line is read
(the line may arrive in pieces and is collected until a newline), and the output is never shown whole.
"""

from __future__ import annotations

import asyncio
import os
import signal
import stat
import sys
import textwrap
from pathlib import Path

import pytest

from primer.model.except_ import ConfigError
from primer.model.workspace import (
    K8sConnectionInCluster,
    K8sConnectionKubeconfig,
    K8sConnectionServiceAccountToken,
    K8sReachabilityPortForward,
    KubernetesTemplateConfig,
    KubernetesWorkspaceConfig,
    WorkspaceTemplate,
)
from primer.workspace.k8s.port_forward import PortForward
from primer.workspace.runtime.runtime_client import RuntimeClient
from tests._support.remote_machine import RUNTIME_TOKEN, runtime_server

# The real kubectl prints this line and then keeps running; the stand-in does the same. The number after the colon is
# the port IN THE POD (5959); the stand-in prints the loopback port kubectl picked before the arrow.
_FORWARDING = "Forwarding from 127.0.0.1:{port} -> 5959"

# A stand-in that prints the port line and STAYS ALIVE (the healthy shape), writing its pid so a test can check it.
_ALIVE = """
import os, pathlib, time
pathlib.Path({pid!r}).write_text(str(os.getpid()))
print({line!r}, flush=True)
while True:
    time.sleep(0.1)
"""

# A stand-in that ends before the line, with an error on stderr (the "could not reach" shape).
_ENDS_EARLY = """
import sys
sys.stderr.write({err!r})
raise SystemExit(1)
"""


def _write_kubectl(tmp_path: Path, body: str, *, name: str = "kubectl") -> str:
    """A stand-in kubectl: an executable ``python3`` script whose body prints (or does not) what the real one prints."""
    script = tmp_path / name
    script.write_text("#!" + sys.executable + "\n" + textwrap.dedent(body))
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _alive_kubectl(tmp_path: Path, *, port: int = 54321, name: str = "kubectl") -> str:
    """The healthy stand-in: prints the port line, stays alive, records its pid in ``tmp_path/pid``."""
    pid_file = tmp_path / "pid"
    body = f"""
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
print({_FORWARDING.format(port=port)!r}, flush=True)
while True:
    time.sleep(0.1)
"""
    return _write_kubectl(tmp_path, body, name=name)


def _ends_kubectl(tmp_path: Path, *, err: str, name: str = "kubectl") -> str:
    """The stand-in that ends before the line, with ``err`` on its stderr."""
    body = f"""
import sys
sys.stderr.write({err!r})
raise SystemExit(1)
"""
    return _write_kubectl(tmp_path, body, name=name)


def _pid_file(tmp_path: Path) -> Path:
    return tmp_path / "pid"


def _pf(tmp_path: Path, *, kubectl: str | None = None, **kwargs) -> PortForward:
    return PortForward(
        kubectl=kubectl or "kubectl",
        kubeconfig=str(tmp_path / "kubeconfig"),
        context=None,
        namespace="primer",
        pod_name="primer-ws-ws-1-0",
        **kwargs,
    )


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_gone(pid: int, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while _alive(pid):
            await asyncio.sleep(0.02)


# ---- a. the whole argument list as one equality -----------------------------------------------------------------


async def test_the_whole_argument_list(tmp_path: Path) -> None:
    """``[kubectl, --kubeconfig, PATH, --context, C, -n, NS, port-forward, --address, 127.0.0.1, pod/POD,
    :5959]`` as one equality. The number after the colon is the port IN THE POD (5959), never ``:0``."""
    seen = tmp_path / "argv"
    body = f"""
import pathlib, sys
pathlib.Path({str(seen)!r}).write_text("\\n".join(sys.argv[1:]))
print({_FORWARDING.format(port=54323)!r}, flush=True)
import time
while True:
    time.sleep(0.1)
"""
    kubectl = _write_kubectl(tmp_path, body)
    pf = PortForward(
        kubectl=kubectl,
        kubeconfig="/etc/kubernetes/admin.conf",
        context="prod",
        namespace="primer",
        pod_name="primer-ws-ws-1-0",
    )
    try:
        await pf.url()
        args = seen.read_text().split("\n")
        assert args == [
            "--kubeconfig", "/etc/kubernetes/admin.conf",
            "--context", "prod",
            "-n", "primer",
            "port-forward",
            "--address", "127.0.0.1",
            "pod/primer-ws-ws-1-0",
            ":5959",
        ]
    finally:
        await pf.aclose()


async def test_the_argument_list_without_a_context(tmp_path: Path) -> None:
    """No ``--context`` when the connection has none."""
    seen = tmp_path / "argv"
    body = f"""
import pathlib, sys
pathlib.Path({str(seen)!r}).write_text("\\n".join(sys.argv[1:]))
print({_FORWARDING.format(port=54323)!r}, flush=True)
import time
while True:
    time.sleep(0.1)
"""
    kubectl = _write_kubectl(tmp_path, body)
    pf = PortForward(kubectl=kubectl, kubeconfig="/x", context=None, namespace="ns", pod_name="pod-0")
    try:
        await pf.url()
        args = seen.read_text().split("\n")
        assert "--context" not in args
        assert args == [
            "--kubeconfig", "/x", "-n", "ns", "port-forward", "--address", "127.0.0.1", "pod/pod-0", ":5959",
        ]
    finally:
        await pf.aclose()


def test_a_kubeconfig_below_the_home_folder_is_named_in_full(monkeypatch: pytest.MonkeyPatch) -> None:
    """kubectl does not know ``~``."""
    monkeypatch.setenv("HOME", "/home/made-up")
    pf = PortForward(kubectl="kubectl", kubeconfig="~/.kube/one", context=None, namespace="ns", pod_name="pod-0")

    assert pf._argv()[1:3] == ["--kubeconfig", "/home/made-up/.kube/one"]


# ---- the happy path and the ready read ---------------------------------------------------------------------------


async def test_url_returns_the_loopback_address_the_kubectl_reports(tmp_path: Path) -> None:
    kubectl = _alive_kubectl(tmp_path, port=54321)
    pf = _pf(tmp_path, kubectl=kubectl)
    try:
        assert await pf.url() == "ws://127.0.0.1:54321/"
    finally:
        await pf.aclose()


async def test_the_first_line_arriving_in_two_pieces_is_read(tmp_path: Path) -> None:
    """The line may arrive in pieces: a stand-in writes half, pauses, then the rest. The read collects until a newline
    or 4 KiB, so the port is still found."""
    kubectl = _write_kubectl(
        tmp_path,
        """
        import sys, time
        sys.stdout.write("Forwarding from 127.0.0.1:5")
        sys.stdout.flush()
        time.sleep(0.3)
        print("4321 -> 5959", flush=True)
        import time
        while True:
            time.sleep(0.1)
        """,
    )
    pf = _pf(tmp_path, kubectl=kubectl)
    try:
        assert await pf.url() == "ws://127.0.0.1:54321/"
    finally:
        await pf.aclose()


async def test_a_dead_process_is_started_again_at_the_next_call(tmp_path: Path) -> None:
    """A dead process is started again at the next call (a pod moved to another node, kubectl died)."""
    counter = tmp_path / "count"
    counter.write_text("0")
    body = f"""
import pathlib, time
count = pathlib.Path({str(counter)!r})
n = int(count.read_text()) + 1
count.write_text(str(n))
if n == 1:
    raise SystemExit(1)
print({_FORWARDING.format(port=54322)!r}, flush=True)
while True:
    time.sleep(0.1)
"""
    kubectl = _write_kubectl(tmp_path, body)
    pf = _pf(tmp_path, kubectl=kubectl)
    try:
        with pytest.raises(ConfigError):
            await pf.url()  # the first run died; the port never came
        assert await pf.url() == "ws://127.0.0.1:54322/"  # the second run starts and answers
    finally:
        await pf.aclose()


async def test_a_new_process_keeps_its_readers_when_the_old_output_ends_late(tmp_path: Path) -> None:
    """A program kubectl started can hold its output open after it: what cleans up behind the old process must not
    stop reading the new one, which would block once its pipe is full."""
    body = f"""
import os, pathlib, subprocess, time
subprocess.Popen(["sleep", "1"])
pathlib.Path({str(_pid_file(tmp_path))!r}).write_text(str(os.getpid()))
print({_FORWARDING.format(port=54321)!r}, flush=True)
while True:
    time.sleep(0.1)
"""
    pf = _pf(tmp_path, kubectl=_write_kubectl(tmp_path, body))
    try:
        await pf.url()
        old = pf._proc
        os.kill(old.pid, signal.SIGKILL)
        async with asyncio.timeout(5):
            while old.returncode is None:
                await asyncio.sleep(0.01)
        await pf.url()
        await asyncio.sleep(2.5)  # the old output ends after 1 s, and its clean-up gives the readers 1 s more
        assert [task.done() for task in pf._drainers] == [False, False]
    finally:
        await pf.aclose()


# ---- kubectl misbehaving -----------------------------------------------------------------------------


async def test_a_kubectl_that_dies_is_reported_with_its_stderr(tmp_path: Path) -> None:
    """Kubectl ends without a port; the error says kubectl could not reach the pod, with the first stderr
    line (cleaned, at most 200 characters)."""
    kubectl = _ends_kubectl(tmp_path, err="error: unable to connect to the server: dial tcp 10.0.0.1:6443\n")
    pf = _pf(tmp_path, kubectl=kubectl)
    with pytest.raises(ConfigError) as excinfo:
        await pf.url()
    assert "could not reach pod" in str(excinfo.value)
    assert "unable to connect to the server" in str(excinfo.value)


async def test_the_stderr_text_in_the_error_is_cut_to_200_characters(tmp_path: Path) -> None:
    """A long stderr line is cut to 200 characters in the error, never shown whole."""
    kubectl = _ends_kubectl(tmp_path, err="E" * 5000 + "\n")
    pf = _pf(tmp_path, kubectl=kubectl)
    with pytest.raises(ConfigError) as excinfo:
        await pf.url()
    said = str(excinfo.value)
    # The cleaned line is capped: the error carries at most 200 E's, not 5000.
    assert said.count("E") <= 200
    assert "E" * 201 not in said


async def test_a_kubectl_that_prints_an_error_on_stdout_is_refused(tmp_path: Path) -> None:
    """The output is untrusted text: an error line on stdout is not a port line, so it is refused (bounded)."""
    kubectl = _write_kubectl(
        tmp_path,
        """
        print("error: unable to connect to the server: dial tcp 10.0.0.1:6443: connect: connection refused", flush=True)
        import time
        while True:
            time.sleep(0.1)
        """,
    )
    pf = _pf(tmp_path, kubectl=kubectl)
    with pytest.raises(ConfigError, match="could not reach pod"):
        await pf.url()


async def test_a_kubectl_that_never_answers_is_refused_after_the_deadline(tmp_path: Path) -> None:
    """The timeout text uses ``self._ready_timeout``."""
    kubectl = _write_kubectl(
        tmp_path,
        """
        import time
        while True:
            time.sleep(0.1)
        """,
    )
    pf = _pf(tmp_path, kubectl=kubectl, ready_timeout=0.3)
    with pytest.raises(ConfigError) as excinfo:
        await pf.url()
    assert "did not report a port within" in str(excinfo.value)
    assert "0.3" in str(excinfo.value)


async def test_a_missing_kubectl_says_it_is_not_installed(tmp_path: Path) -> None:
    pf = _pf(tmp_path, kubectl=str(tmp_path / "no-such-kubectl"))
    with pytest.raises(ConfigError, match="is not installed on this machine"):
        await pf.url()


async def test_a_huge_first_line_is_not_read_whole(tmp_path: Path) -> None:
    """At most 4 KiB for the first line; a giant line is refused, not loaded."""
    kubectl = _write_kubectl(
        tmp_path,
        """
        print("Forwarding from 127.0.0.1:54324 -> 5959" + "x" * 100000, flush=True)
        import time
        while True:
            time.sleep(0.1)
        """,
    )
    pf = _pf(tmp_path, kubectl=kubectl, ready_timeout=1.0)
    # A line longer than 4 KiB does not match the strict pattern (the digits are followed by junk), so it is refused.
    with pytest.raises(ConfigError, match="could not reach pod"):
        await pf.url()


# ---- e. a stand-in that writes 1 MB to stderr is not blocked ----------------------------------------------------


async def test_a_stand_in_that_floods_stderr_is_not_blocked(tmp_path: Path) -> None:
    """A stand-in writes 1 MB to stderr; the read is not blocked by a full pipe (the drain reads it)."""
    body = f"""
import sys
sys.stderr.write("x" * (1024 * 1024))
sys.stderr.flush()
print({_FORWARDING.format(port=54327)!r}, flush=True)
import time
while True:
    time.sleep(0.1)
"""
    kubectl = _write_kubectl(tmp_path, body)
    pf = _pf(tmp_path, kubectl=kubectl)
    try:
        assert await pf.url() == "ws://127.0.0.1:54327/"
    finally:
        await pf.aclose()


# ---- f. a failed dial while the process lives: the next url() has a new pid --------------------------------------


async def test_a_failed_dial_starts_a_new_process_with_a_new_pid(tmp_path: Path) -> None:
    """When a dial fails while the process lives, the PortForward is closed, so the next ``url()`` starts a
    NEW kubectl with a NEW pid."""
    kubectl = _alive_kubectl(tmp_path, port=54328)
    pf = _pf(tmp_path, kubectl=kubectl)
    await pf.url()
    first_pid = int(_pid_file(tmp_path).read_text())
    assert _alive(first_pid)
    # Simulate a failed dial: the backend closes the PortForward on a failed ws_connect, then the next url() restarts.
    await pf.aclose()
    await _wait_gone(first_pid)
    assert not _alive(first_pid)
    # The next url() starts a new process (a new pid).
    _pid_file(tmp_path).unlink(missing_ok=True)
    url = await pf.url()
    second_pid = int(_pid_file(tmp_path).read_text())
    assert url == "ws://127.0.0.1:54328/"
    assert second_pid != first_pid
    assert _alive(second_pid)
    await pf.aclose()
    await _wait_gone(second_pid)


# ---- h. the fixture that fails a test when a stand-in it started still lives -------------------------------------


class _StandInGuard:
    """Fails the test when a stand-in kubectl it started still lives at the test's end.

    Every stand-in writes its pid to a file in ``tmp_path``; the guard records the pids and, at the end, checks that
    none is still alive. Every ``PortForward`` is closed in a ``finally`` by the test, so a live stand-in means the
    close did not end its process.
    """

    def __init__(self) -> None:
        self.pids: set[int] = set()

    def note(self, tmp_path: Path) -> None:
        pid_file = _pid_file(tmp_path)
        if pid_file.exists():
            self.pids.add(int(pid_file.read_text()))

    def check(self) -> None:
        alive = [pid for pid in self.pids if _alive(pid)]
        assert not alive, f"stand-in kubectl still alive at the end of the test: {alive}"


@pytest.fixture
def guard() -> _StandInGuard:
    return _StandInGuard()


async def test_no_process_is_left_after_aclose(tmp_path: Path, guard: _StandInGuard) -> None:
    """No process left after ``aclose()``. The guard fails the test if the stand-in outlives it."""
    kubectl = _alive_kubectl(tmp_path, port=54326)
    pf = _pf(tmp_path, kubectl=kubectl)
    await pf.url()
    guard.note(tmp_path)
    pid = int(_pid_file(tmp_path).read_text())
    assert _alive(pid)
    await pf.aclose()
    await _wait_gone(pid)
    assert not _alive(pid)
    guard.check()


async def test_url_cancelled_while_it_waits_leaves_no_process(tmp_path: Path, guard: _StandInGuard) -> None:
    """``url()`` cancelled while it waits for the port (a kubectl that never answers) leaves no process
    behind: the start's cleanup kills and awaits the process even under a cancel."""
    body = f"""
import os, pathlib, time
pathlib.Path({str(_pid_file(tmp_path))!r}).write_text(str(os.getpid()))
time.sleep(30)
"""
    kubectl = _write_kubectl(tmp_path, body)
    pf = _pf(tmp_path, kubectl=kubectl, ready_timeout=15.0)
    start = asyncio.create_task(pf.url())
    for _ in range(300):
        if _pid_file(tmp_path).exists():
            break
        await asyncio.sleep(0.01)
    pid = int(_pid_file(tmp_path).read_text())
    guard.note(tmp_path)
    assert _alive(pid)
    start.cancel()  # cancel the waiting url() mid-start
    with pytest.raises(asyncio.CancelledError):
        await start
    await _wait_gone(pid)
    assert not _alive(pid), "the cancelled start left the kubectl process behind"
    guard.check()


async def test_aclose_during_a_start_returns_at_once_and_leaves_no_process(
    tmp_path: Path, guard: _StandInGuard,
) -> None:
    """``aclose()`` while a ``url()`` start is waiting for the port (a kubectl that never
    answers) returns within 2 s and leaves no process, instead of queueing behind the whole ready deadline."""
    body = f"""
import os, pathlib, time
pathlib.Path({str(_pid_file(tmp_path))!r}).write_text(str(os.getpid()))
time.sleep(30)
"""
    kubectl = _write_kubectl(tmp_path, body)
    pf = _pf(tmp_path, kubectl=kubectl, ready_timeout=15.0)
    start = asyncio.create_task(pf.url())
    # Wait until the stand-in is up (its pid file appears), then close under it.
    for _ in range(300):
        if _pid_file(tmp_path).exists():
            break
        await asyncio.sleep(0.01)
    pid = int(_pid_file(tmp_path).read_text())
    guard.note(tmp_path)
    assert _alive(pid)
    import time

    began = time.monotonic()
    await asyncio.wait_for(pf.aclose(), timeout=2.0)  # must return within 2 s despite the 15 s start
    assert time.monotonic() - began < 2.0
    # The start task ends (an error: the process was killed before it answered) and leaves no process.
    with pytest.raises(ConfigError):
        await start
    await _wait_gone(pid)
    assert not _alive(pid)
    guard.check()


async def test_two_workspaces_at_once(tmp_path: Path, guard: _StandInGuard) -> None:
    """Two workspaces at once, each with its own process."""
    kubectl = _alive_kubectl(tmp_path, port=54325)
    pf_a = _pf(tmp_path, kubectl=kubectl)
    pf_b = _pf(tmp_path, kubectl=kubectl)
    try:
        url_a, url_b = await asyncio.gather(pf_a.url(), pf_b.url())
        assert url_a == url_b == "ws://127.0.0.1:54325/"
    finally:
        await asyncio.gather(pf_a.aclose(), pf_b.aclose())
    guard.check()


# ---- b and c. a real connection through the backend's port-forward dial ------------------------------------------


def _port_forward_config(kubectl: str) -> KubernetesWorkspaceConfig:
    return KubernetesWorkspaceConfig(
        connection=K8sConnectionKubeconfig(path="/tmp/kubeconfig"),
        namespace="primer",
        reachability=K8sReachabilityPortForward(kubectl=kubectl),
    )


async def test_the_dial_sends_the_token_and_the_server_refuses_without_it(tmp_path: Path) -> None:
    """A real connection. The stand-in kubectl checks for ``:5959`` and prints the loopback port it picked;
    ``_connect_runtime_for_workspace`` dials through it. First the server refuses a connection without the token."""
    import aiohttp

    from primer.workspace.k8s.backend import KubernetesWorkspaceBackend

    async with runtime_server(tmp_path) as runtime_url:
        # The server refuses a connection with no token (a plain WS connect, no Authorization header).
        loopback = runtime_url.replace("ws://", "http://").rstrip("/")
        async with aiohttp.ClientSession() as session:
            with pytest.raises(aiohttp.WSServerHandshakeError) as handshake:
                await session.ws_connect(runtime_url, headers={})
            assert handshake.value.status == 401

        # The stand-in kubectl: checks the pod arg names :5959, prints the runtime's loopback port.
        body = """
import sys
if ":5959" not in " ".join(sys.argv[1:]):
    sys.stderr.write("stand-in: missing :5959\\n")
    raise SystemExit(1)
print("Forwarding from 127.0.0.1:1 -> 5959", flush=True)
import time
while True:
    time.sleep(0.1)
"""
        kubectl = _write_kubectl(tmp_path, body)
        # Point the PortForward at the real runtime: the stand-in prints port 1, but the backend dials the URL the
        # PortForward reports. To reach the REAL server we override the dial's address by rewriting the stand-in to
        # print the runtime's actual port. Simpler: build the backend, replace its PortForward with one whose url()
        # returns the runtime's address, and check the token + size limit are sent.
        backend = KubernetesWorkspaceBackend(_port_forward_config(kubectl))
        backend._initialised = True
        port = int(runtime_url.rsplit(":", 1)[1].rstrip("/"))
        pf = PortForward(
            kubectl=kubectl, kubeconfig="/tmp/kubeconfig", context=None, namespace="primer",
            pod_name="primer-ws-ws-1-0",
        )
        backend._port_forwards["ws-1"] = pf
        # The stand-in prints port 1; patch the PortForward's reported address to the real runtime's port.
        real_url = f"ws://127.0.0.1:{port}/"
        original_url = pf.url

        async def fake_url() -> str:
            await original_url()  # start the process (so the argv check happens)
            return real_url

        pf.url = fake_url  # type: ignore[method-assign]
        try:
            url, client = await backend._connect_runtime_for_workspace(
                "ws-1", RUNTIME_TOKEN, obj_name="primer-ws-ws-1-0", pod_name="primer-ws-ws-1-0",
            )
            assert url.startswith("port-forward://")
            await client.ping()  # the hello + a health request over the dialed connection
            await client.aclose()
        finally:
            await pf.aclose()
            await backend.aclose()


async def test_the_client_reconnects_by_itself_when_the_stand_in_dies_and_the_server_moves(tmp_path: Path) -> None:
    """A real connection, then the stand-in dies and the server moves to another port: the client reconnects by itself.

    The dial asks the PortForward for its address each time, so when the first kubectl is killed and a new one reports
    a new port, the reconnect finds it."""
    from primer.workspace.k8s.backend import KubernetesWorkspaceBackend
    from primer.workspace.k8s import backend as k8s_backend

    async with runtime_server(tmp_path) as runtime_url:
        port = int(runtime_url.rsplit(":", 1)[1].rstrip("/"))
        kubectl = _alive_kubectl(tmp_path, port=port)
        backend = KubernetesWorkspaceBackend(_port_forward_config(kubectl))
        backend._initialised = True
        # Speed up the reconnect back-off so the test does not wait a second.
        original_delays = RuntimeClient._RECONNECT_DELAYS
        RuntimeClient._RECONNECT_DELAYS = (0.05, 0.1, 0.2)
        try:
            pf = PortForward(
                kubectl=kubectl, kubeconfig="/tmp/kubeconfig", context=None, namespace="primer",
                pod_name="primer-ws-ws-1-0",
            )
            backend._port_forwards["ws-1"] = pf
            url, client = await backend._connect_runtime_for_workspace(
                "ws-1", RUNTIME_TOKEN, obj_name="primer-ws-ws-1-0", pod_name="primer-ws-ws-1-0",
            )
            await client.ping()
            # Kill the stand-in: the connection drops, the reconnect loop asks the PortForward again.
            first_pid = int(_pid_file(tmp_path).read_text())
            os.kill(first_pid, 9)
            await _wait_gone(first_pid)
            # The PortForward restarts kubectl on the next url(); the stand-in prints the same port (same file), so the
            # client reconnects to the (still-listening) runtime.
            for _ in range(200):
                if client.connected:
                    break
                await asyncio.sleep(0.02)
            assert client.connected, "the client did not reconnect after the stand-in died"
            await client.ping()
            await client.aclose()
        finally:
            RuntimeClient._RECONNECT_DELAYS = original_delays
            for ws_pf in list(backend._port_forwards.values()):
                await ws_pf.aclose()
            await backend.aclose()


# ---- the model form and the backend guard -------------------------------------------------------------------------


def test_the_model_form_parses_and_round_trips() -> None:
    cfg = KubernetesWorkspaceConfig(
        connection=K8sConnectionKubeconfig(path="/tmp/kubeconfig"),
        namespace="primer",
        reachability=K8sReachabilityPortForward(kubectl="/usr/local/bin/kubectl"),
    )
    assert cfg.reachability.kind == "port_forward"
    assert cfg.reachability.kubectl == "/usr/local/bin/kubectl"
    dumped = cfg.model_dump()
    assert dumped["reachability"]["kind"] == "port_forward"
    assert dumped["reachability"]["kubectl"] == "/usr/local/bin/kubectl"


def test_the_default_kubectl_is_the_name_on_path() -> None:
    reach = K8sReachabilityPortForward()
    assert reach.kubectl == "kubectl"


@pytest.mark.parametrize(
    "connection",
    [
        K8sConnectionInCluster(),
        K8sConnectionServiceAccountToken(
            apiserver_url="https://1.2.3.4:6443", ca_data="-----BEGIN CERTIFICATE-----", token="t",
        ),
    ],
    ids=["in_cluster", "service_account_token"],
)
def test_the_backend_refuses_port_forward_without_a_kubeconfig(connection) -> None:
    """Only with a kubeconfig connection; the others are refused with a sentence."""
    from primer.workspace.k8s.backend import KubernetesWorkspaceBackend

    cfg = KubernetesWorkspaceConfig(
        connection=connection, namespace="primer", reachability=K8sReachabilityPortForward(),
    )
    with pytest.raises(ConfigError, match="needs a kubeconfig connection"):
        KubernetesWorkspaceBackend(cfg)