"""runtime_status and discover_models: the claude CLI on the host.

Only facts a worker can check locally are produced: installed, version,
logged in, meets-minimum and the model names. The CLI's auth output and model
listing carry account details (email, org); those are dropped at the source
and must never appear here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from pathlib import Path

import pytest

from primer.llm.claude_code.status import discover_models, runtime_status

from tests.llm.claude_code.fake_claude import fake_claude  # noqa: F401  (fixture)


async def test_status_reads_version_and_login(fake_claude):
    s = await runtime_status(fake_claude, env={"FAKE_CLAUDE_LOGGED_IN": "1"})
    assert (s.installed, s.version, s.logged_in, s.meets_minimum) == (True, "2.1.322", True, True)


async def test_status_missing_binary():
    s = await runtime_status("/nonexistent/claude", env={})
    assert s.installed is False and s.logged_in is False


async def test_status_old_version(fake_claude):
    s = await runtime_status(fake_claude, env={"FAKE_CLAUDE_VERSION": "2.1.300", "FAKE_CLAUDE_LOGGED_IN": "1"})
    assert s.meets_minimum is False


async def test_status_logged_out(fake_claude):
    s = await runtime_status(fake_claude, env={"FAKE_CLAUDE_LOGGED_IN": "0"})
    assert (s.installed, s.logged_in, s.meets_minimum) == (True, False, True)


async def test_discovery_lists_what_the_cli_reports(fake_claude, tmp_path, monkeypatch):
    record = tmp_path / "record.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    models, st = await discover_models(fake_claude, pass_env=["FAKE_CLAUDE_RECORD"])
    assert st.logged_in is True
    assert models == [  # no "default", and nothing of the account
        {"name": "opus", "display_name": "Opus"},
        {"name": "fable", "display_name": "Fable"},
        {"name": "claude-opus-4-8", "display_name": "Opus 4.8"},
    ]
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert json.loads(seen["stdin"])["request"] == {"subtype": "initialize"}
    assert seen["argv"][seen["argv"].index("--setting-sources") + 1] == ""
    assert seen["cwd_entries"] == [] and Path(seen["cwd"]) != Path.cwd()


@pytest.mark.parametrize("answer", [
    "not json",
    '{"type": "control_response", "response": {"subtype": "error", "error": "no"}}',
    '{"type": "control_response", "response": {"subtype": "success", "response": {}}}',
    '{"type": "control_response", "response": {"subtype": "success", "response": {"models": "opus"}}}',
    '{"type": "control_response", "response": {"subtype": "success", "response": {"models": [{"value": "default"}]}}}',
], ids=["broken", "error", "no-models", "not-a-list", "only-default"])
async def test_discovery_of_an_unusable_answer_is_empty(fake_claude, monkeypatch, answer):
    monkeypatch.setenv("FAKE_CLAUDE_INITIALIZE", answer)
    models, st = await discover_models(fake_claude, pass_env=["FAKE_CLAUDE_INITIALIZE"])
    assert (models, st.logged_in) == ([], True)


async def test_discovery_logged_out_lists_nothing(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_LOGGED_IN", "0")
    models, st = await discover_models(fake_claude, pass_env=["FAKE_CLAUDE_LOGGED_IN"])
    assert (models, st.logged_in) == ([], False)


async def test_a_cancelled_status_check_kills_the_child(tmp_path):
    """A cancelled request (a client disconnect while communicate() is awaited) must not leave the child running:
    the process group is killed before the cancellation goes on."""
    marker = tmp_path / "pid"
    script = tmp_path / "hang.sh"
    script.write_text(f"#!/bin/sh\necho $$ > {marker}\nsleep 30\n", encoding="utf-8")
    script.chmod(0o755)
    task = asyncio.create_task(runtime_status(str(script), env={}))
    # Poll for the marker BEFORE cancelling: a fixed sleep can land before the
    # child starts (a cancel-never-saw-a-child test is not a cancellation test).
    for _ in range(100):
        if marker.exists():
            break
        await asyncio.sleep(0.02)
    assert marker.exists(), "the child never started within 2 s"
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    pid = int(marker.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return  # the child is gone
        await asyncio.sleep(0.05)
    pytest.fail("the child is still alive 2 s after the cancel")
