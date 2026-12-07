"""Tests for the graceful self restart (self-repair plan, Task 4)."""

from __future__ import annotations

import atexit
import json
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from primer.diagnostics import restart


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
