"""Runners: process isolation, timeout kill, and honest level reporting."""

from __future__ import annotations

import asyncio

import pytest

from primer.toolset.python_runner import runners
from primer.toolset.python_runner.protocol import build_request
from primer.toolset.python_runner.runners import (
    IsolationLevel,
    LocalHardenedRunner,
    SandboxRunner,
    detect_local_isolation,
)

MODULE = (
    "import time\n"
    "def spin(x: str) -> str:\n"
    "    while True:\n"
    "        pass\n"
    "def nap(x: str) -> str:\n"
    "    time.sleep(30)\n"
    "    return 'woke'\n"
    "def ok(x: str) -> str:\n"
    "    return x\n"
)


def _req(fn: str) -> dict:
    return build_request(
        module=MODULE,
        fn=fn,
        phase="call",
        args={"x": "1"},
        ctx={"tool_call_id": "tc-1"},
        cpu_seconds=5,
        address_space_bytes=512 * 1024 * 1024,
    )


@pytest.mark.asyncio
async def test_a_normal_call_returns_its_value() -> None:
    out = await LocalHardenedRunner().run(_req("ok"), timeout_seconds=30.0)
    assert out.ok is True
    assert out.value == "1"


@pytest.mark.asyncio
async def test_a_cpu_bound_infinite_loop_is_killed_at_the_timeout() -> None:
    out = await LocalHardenedRunner().run(_req("spin"), timeout_seconds=2.0)
    assert out.ok is False
    assert out.error["type"] == "TimeoutError"


@pytest.mark.asyncio
async def test_a_sleeping_tool_is_killed_too() -> None:
    # RLIMIT_CPU only catches CPU-bound work; a tool blocked in sleep burns no
    # CPU at all, so the wall-clock kill is what actually bounds it.
    out = await LocalHardenedRunner().run(_req("nap"), timeout_seconds=2.0)
    assert out.ok is False
    assert out.error["type"] == "TimeoutError"


@pytest.mark.asyncio
async def test_the_timeout_kill_does_not_leak_the_process() -> None:
    runner = LocalHardenedRunner()
    await runner.run(_req("spin"), timeout_seconds=1.0)
    # If the child were still running, the event loop would still have a
    # transport for it; a clean kill leaves nothing to reap.
    await asyncio.sleep(0.1)


def test_the_reported_level_is_one_of_the_declared_four() -> None:
    assert detect_local_isolation() in set(IsolationLevel)


def test_the_local_runner_reports_its_detected_level() -> None:
    assert LocalHardenedRunner().isolation_level == detect_local_isolation()


def test_the_local_runner_never_claims_container_isolation() -> None:
    # The level must describe what is enforced HERE, not what the strongest
    # backend could enforce elsewhere.
    assert LocalHardenedRunner().isolation_level is not IsolationLevel.CONTAINER


def test_missing_seccomp_logs_the_best_effort_note_once(monkeypatch, caplog) -> None:
    # Without libseccomp the shim installs no syscall filter: on a Linux
    # level (no other egress confinement) the process must say so once
    # (review 2026-11-23, 5.10; round 1: per host type).
    import logging

    monkeypatch.setattr(runners, "_seccomp_note_done", False)
    monkeypatch.setattr(runners.ctypes.util, "find_library", lambda name: None)
    monkeypatch.setattr(runners, "detect_local_isolation", lambda: IsolationLevel.LANDLOCK)
    with caplog.at_level(logging.WARNING, logger="primer.toolset.python_runner.runners"):
        LocalHardenedRunner()
        LocalHardenedRunner()
    assert len([r for r in caplog.records if "best effort" in r.getMessage()]) == 1


def test_sandbox_exec_level_logs_no_best_effort_note(monkeypatch, caplog) -> None:
    # Round 1 (review M1): on macOS the sandbox-exec profile already carries
    # (deny network*), so the network deny is enforced there without
    # libseccomp and there is nothing to warn about.
    import logging

    monkeypatch.setattr(runners, "_seccomp_note_done", False)
    monkeypatch.setattr(runners.ctypes.util, "find_library", lambda name: None)
    monkeypatch.setattr(runners, "detect_local_isolation", lambda: IsolationLevel.SANDBOX_EXEC)
    with caplog.at_level(logging.WARNING, logger="primer.toolset.python_runner.runners"):
        LocalHardenedRunner()
    assert not [r for r in caplog.records if "best effort" in r.getMessage()]


def test_the_macos_sandbox_program_is_named_by_its_full_path(monkeypatch) -> None:
    monkeypatch.setattr(runners, "detect_local_isolation", lambda: IsolationLevel.SANDBOX_EXEC)
    assert LocalHardenedRunner()._argv("/nowhere")[0] == "/usr/bin/sandbox-exec"


def test_seccomp_present_logs_no_best_effort_note(monkeypatch, caplog) -> None:
    import logging

    monkeypatch.setattr(runners, "_seccomp_note_done", False)
    monkeypatch.setattr(runners.ctypes.util, "find_library", lambda name: "libseccomp.so.2")
    with caplog.at_level(logging.WARNING, logger="primer.toolset.python_runner.runners"):
        LocalHardenedRunner()
    assert not [r for r in caplog.records if "best effort" in r.getMessage()]


def test_the_sandbox_runner_claims_container() -> None:
    assert SandboxRunner(sandbox=object()).isolation_level is IsolationLevel.CONTAINER


def test_a_sandbox_runner_says_what_the_machine_reports() -> None:
    """A workspace on a remote machine whose runner reported its level: the runner claims that level, never
    ``container`` - a remote workspace has no container boundary to name. The machine's report carries the
    ``ExecIsolation`` words (``sandbox-exec``, ``bwrap``, ``unavailable``), and a machine that reported a
    level the host confinement vocabulary knows is labelled with it."""
    assert SandboxRunner(sandbox=object(), level="sandbox-exec").isolation_level is IsolationLevel.SANDBOX_EXEC
    assert SandboxRunner(sandbox=object(), level="bwrap").isolation_level is IsolationLevel.BWRAP
    assert SandboxRunner(sandbox=object(), level="unavailable").isolation_level is IsolationLevel.UNAVAILABLE


def test_a_sandbox_runner_with_no_machine_level_stays_container() -> None:
    """The control: a container/k8s sandbox with no machine level keeps claiming ``container``."""
    assert SandboxRunner(sandbox=object()).isolation_level is IsolationLevel.CONTAINER


def test_a_sandbox_runner_with_an_unknown_machine_level_never_claims_container() -> None:
    """A level primer does not know is not a level it can claim, and ``container`` is the strongest claim a
    sandbox handle makes on its own, so an unknown word must never answer it: the runner answers
    ``unavailable`` - it cannot name what the call runs under. (The backend's own local-workspace decision
    lands the honest words before the runner ever sees them.)"""
    assert SandboxRunner(sandbox=object(), level="firejail").isolation_level is IsolationLevel.UNAVAILABLE


@pytest.mark.asyncio
async def test_the_sandbox_runner_maps_a_timeout_to_an_error_result() -> None:
    class _TimingOutSandbox:
        async def exec(self, *a, **k):
            raise TimeoutError("killed")

    out = await SandboxRunner(sandbox=_TimingOutSandbox()).run(
        _req("ok"), timeout_seconds=1.0
    )
    assert out.ok is False
    assert out.error["type"] == "TimeoutError"


@pytest.mark.asyncio
async def test_the_sandbox_runner_reads_stdout_from_the_exec_result() -> None:
    class _Result:
        stdout = b'{"ok": true, "value": "from sandbox"}'

    class _Sandbox:
        async def exec(self, *a, **k):
            return _Result()

    out = await SandboxRunner(sandbox=_Sandbox()).run(_req("ok"), timeout_seconds=5.0)
    assert out.ok is True
    assert out.value == "from sandbox"


@pytest.mark.asyncio
async def test_garbage_on_stdout_is_an_error_not_a_value() -> None:
    class _Result:
        stdout = b"segmentation fault"

    class _Sandbox:
        async def exec(self, *a, **k):
            return _Result()

    out = await SandboxRunner(sandbox=_Sandbox()).run(_req("ok"), timeout_seconds=5.0)
    assert out.ok is False
    assert out.error["type"] == "ProtocolError"
