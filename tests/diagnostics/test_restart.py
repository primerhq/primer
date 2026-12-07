"""Tests for the graceful self restart (self-repair plan, Task 4)."""

from __future__ import annotations

import atexit
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from primer.diagnostics import restart

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_state():
    """The restart module is a process-wide singleton; each test starts clean."""
    restart._reset_for_test()
    yield
    restart._reset_for_test()


def _patch_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PRIMER_SQLITE_PATH", str(tmp_path / "data" / "data.sqlite"))


def _journal_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "self-repair" / "restarts.jsonl"


def test_returns_before_any_signal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The ticket is in the caller's hand before the delay elapses and the signal goes out."""
    _patch_data_dir(monkeypatch, tmp_path)
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: calls.append((pid, sig)))
    ticket = restart.request_restart("a test reason", delay_seconds=5.0)
    assert calls == []
    assert isinstance(ticket, restart.RestartTicket)
    assert isinstance(ticket.requested_at, datetime)
    assert ticket.reason == "a test reason"
    assert ticket.pid == os.getpid()


def test_sigterm_to_own_pid_after_the_delay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_data_dir(monkeypatch, tmp_path)
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: calls.append((pid, sig)))
    restart.request_restart("delay", delay_seconds=0.05)
    deadline = time.monotonic() + 2.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == [(os.getpid(), signal.SIGTERM)]


def test_second_request_while_pending_returns_the_pending_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    first = restart.request_restart("first", delay_seconds=5.0)
    second = restart.request_restart("second", delay_seconds=5.0)
    assert second is first
    assert restart.last_restart() is first


def test_no_restart_means_no_ticket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_data_dir(monkeypatch, tmp_path)
    assert restart.last_restart() is None


def test_reason_is_written_to_the_journal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    ticket = restart.request_restart("the reason", delay_seconds=5.0)
    journal = _journal_path(tmp_path)
    assert journal.exists()
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["reason"] == "the reason"
    assert entry["pid"] == ticket.pid
    assert entry["requested_at"] == ticket.requested_at.isoformat()


def test_journal_appends_one_line_per_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    restart.request_restart("a", delay_seconds=5.0)
    restart._reset_for_test()
    restart.request_restart("b", delay_seconds=5.0)
    lines = _journal_path(tmp_path).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["reason"] for line in lines] == ["a", "b"]


def test_atexit_hook_reexecs_only_when_requested(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """With a request in flight the registered hook re-execs the same command line, once per request."""
    _patch_data_dir(monkeypatch, tmp_path)
    registered: list = []
    monkeypatch.setattr(atexit, "register", registered.append)
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    restart.request_restart("the reason", delay_seconds=5.0)
    restart.request_restart("again", delay_seconds=5.0)
    assert len(registered) == 1
    exec_calls: list = []
    monkeypatch.setattr(os, "execv", lambda exe, argv: exec_calls.append((exe, argv)))
    registered[0]()
    assert exec_calls == [(sys.executable, [sys.executable, *sys.orig_argv[1:]])]


def test_atexit_hook_is_a_noop_without_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain shutdown must not re-exec: the hook re-execs only a requested restart."""
    exec_calls: list = []
    monkeypatch.setattr(os, "execv", lambda exe, argv: exec_calls.append((exe, argv)))
    restart._reexec_if_requested()
    assert exec_calls == []


_SUBPROCESS_REEXEC_SCRIPT = """\
import os
import socket
import sys
import threading
import time
from pathlib import Path

witness = Path(os.environ["PRIMER_REEXEC_WITNESS"])
if witness.is_file():
    witness.write_text("reexeced")
    sys.exit(0)
witness.write_text("first")

import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse

from primer.diagnostics import restart

restart.install_restart_signal_handler()
app = Starlette(routes=[("/", lambda r: PlainTextResponse("ok"))])
port = int(sys.argv[1])
config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")


def _request_when_up() -> None:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    restart.request_restart("a unit reason", delay_seconds=0.5, journal_dir=Path(sys.argv[2]))


threading.Thread(target=_request_when_up, daemon=True).start()
uvicorn.Server(config).run()
"""


_SUBPROCESS_PLAIN_SIGTERM_SCRIPT = """\
import sys

import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse

from primer.diagnostics import restart

restart.install_restart_signal_handler()
app = Starlette(routes=[("/", lambda r: PlainTextResponse("ok"))])
config = uvicorn.Config(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
uvicorn.Server(config).run()
"""


_SUBPROCESS_SIG_IGN_SCRIPT = """\
import signal
import sys
import time

import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse

from primer.diagnostics import restart

# the process starts with SIGTERM ignored; the installed handler must keep a
# plain SIGTERM ignored, not turn it into a death
signal.signal(signal.SIGTERM, signal.SIG_IGN)
restart.install_restart_signal_handler()
app = Starlette(routes=[("/", lambda r: PlainTextResponse("ok"))])
config = uvicorn.Config(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
uvicorn.Server(config).run()
time.sleep(60)
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_serving(port: int, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    pytest.fail(f"server on port {port} never came up")


def _child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    return env


def test_graceful_shutdown_reexecs_a_requested_restart_in_a_subprocess(
    tmp_path: Path,
) -> None:
    """A real uvicorn server re-execs through the installed handler after its graceful SIGTERM shutdown.

    The first exec writes a witness file (path passed via env) before arming the
    restart; the re-exec'd process finds it, writes the re-exec marker, and
    exits 0, so a missing marker means the re-exec never happened.
    """
    script = tmp_path / "server.py"
    script.write_text(_SUBPROCESS_REEXEC_SCRIPT, encoding="utf-8")
    witness = tmp_path / "witness"
    journal_dir = tmp_path / "data"
    env = _child_env()
    env["PRIMER_REEXEC_WITNESS"] = str(witness)
    result = subprocess.run(
        [sys.executable, str(script), str(_free_port()), str(journal_dir)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=_REPO_ROOT,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    assert witness.read_text(encoding="utf-8") == "reexeced"
    journal = journal_dir / "self-repair" / "restarts.jsonl"
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["reason"] == "a unit reason"


def test_plain_sigterm_without_a_request_still_exits_by_the_signal(
    tmp_path: Path,
) -> None:
    """With no restart pending the handler hands off to SIG_DFL, so the process still dies by the signal."""
    script = tmp_path / "server.py"
    script.write_text(_SUBPROCESS_PLAIN_SIGTERM_SCRIPT, encoding="utf-8")
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(script), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=_child_env(),
        cwd=_REPO_ROOT,
    )
    try:
        _wait_serving(port)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=30) == -signal.SIGTERM
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_plain_sigterm_stays_ignored_when_the_process_ignored_it_from_the_start(
    tmp_path: Path,
) -> None:
    """A process started with SIGTERM ignored keeps ignoring it: SIGTERM ends the server, not the process."""
    script = tmp_path / "server.py"
    script.write_text(_SUBPROCESS_SIG_IGN_SCRIPT, encoding="utf-8")
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(script), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_child_env(),
        cwd=_REPO_ROOT,
    )
    try:
        _wait_serving(port)
        process.send_signal(signal.SIGTERM)
        time.sleep(5.0)
        assert process.poll() is None, "the process died on a SIGTERM it should keep ignoring"
        process.send_signal(signal.SIGKILL)
        assert process.wait(timeout=10) == -signal.SIGKILL
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_install_is_idempotent_and_a_noop_off_the_main_thread() -> None:
    """Installing twice changes the handler once, and a non-main thread cannot install."""
    before = signal.getsignal(signal.SIGTERM)
    restart.install_restart_signal_handler()
    installed = signal.getsignal(signal.SIGTERM)
    assert installed is not before
    restart.install_restart_signal_handler()
    assert signal.getsignal(signal.SIGTERM) is installed
    observed: list = []

    def _off_thread() -> None:
        restart.install_restart_signal_handler()
        observed.append(signal.getsignal(signal.SIGTERM))

    worker = threading.Thread(target=_off_thread)
    worker.start()
    worker.join()
    assert observed == [installed]
