"""runtime_status and discover_models for the codex CLI on this host.

Only the facts a worker can verify locally come back (installed, version,
logged in, meets minimum): the CLI's ``login status`` output carries account
details (a ChatGPT plan, and with this double an email), and none of them may
reach the result. ``discover_models`` is one bounded app-server probe; the
hidden models of the ``model/list`` answer are filtered out and the
``models_cache.json`` windows are attached.
"""

from __future__ import annotations

import socket
from dataclasses import asdict
from pathlib import Path

import pytest

from primer.llm.codex.process import child_env
from primer.llm.codex.status import discover_models, runtime_status

from tests.llm.codex.fake_codex import fake_codex  # noqa: F401  (fixture)


async def test_status_reads_version_and_login(fake_codex: str):
    s = await runtime_status(fake_codex, env=child_env(["FAKE_CODEX_LOGGED_IN"]))
    assert (s.installed, s.version, s.logged_in, s.meets_minimum) == (True, "0.171.0", True, True)
    assert s.host == socket.gethostname()


async def test_status_retains_zero_account_details(fake_codex: str):
    """The double's logged-in line carries a fake email (and an account); the status holds none of it."""
    s = await runtime_status(fake_codex, env=child_env(["FAKE_CODEX_LOGGED_IN"]))
    assert set(asdict(s)) == {"host", "installed", "version", "logged_in", "meets_minimum"}
    blob = repr(asdict(s))
    assert "ops@example.com" not in blob
    assert "ChatGPT" not in blob
    assert "account" not in blob


async def test_status_logged_out(fake_codex: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FAKE_CODEX_LOGGED_IN", "0")
    s = await runtime_status(fake_codex, env=child_env(["FAKE_CODEX_LOGGED_IN"]))
    assert (s.installed, s.logged_in, s.meets_minimum) == (True, False, True)


async def test_status_below_minimum_version(fake_codex: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FAKE_CODEX_VERSION", "0.170.9")
    s = await runtime_status(fake_codex, env=child_env(["FAKE_CODEX_VERSION"]))
    assert (s.installed, s.version, s.meets_minimum) == (True, "0.170.9", False)


async def test_status_missing_binary():
    s = await runtime_status("/nonexistent/codex", env={})
    assert (s.installed, s.version, s.logged_in, s.meets_minimum) == (False, None, False, False)


async def test_discover_models_filters_hidden_and_attaches_context_lengths(
    fake_codex: str, tmp_path: Path
):
    models, st = await discover_models(fake_codex, codex_home=str(tmp_path / "cxhome"), pass_env=[])
    assert models == [
        {"name": "gpt-6.2-sol", "context_length": 500000},
        {"name": "gpt-6.2-astra", "context_length": 272000},
    ], "the hidden model is filtered out and the windows come from the models_cache"
    assert st.installed and st.meets_minimum and st.logged_in


async def test_discover_models_fails_cleanly_when_logged_out(
    fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("FAKE_CODEX_LOGGED_IN", "0")
    models, st = await discover_models(
        fake_codex, codex_home=str(tmp_path / "cxhome"), pass_env=["FAKE_CODEX_LOGGED_IN"]
    )
    assert models == []
    assert st.installed and st.meets_minimum and not st.logged_in


async def test_discover_models_fails_cleanly_when_below_minimum(
    fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("FAKE_CODEX_VERSION", "0.170.9")
    models, st = await discover_models(
        fake_codex, codex_home=str(tmp_path / "cxhome"), pass_env=["FAKE_CODEX_VERSION"]
    )
    assert models == []
    assert st.installed and not st.meets_minimum


async def test_discover_models_missing_binary_is_empty():
    models, st = await discover_models("/nonexistent/codex", codex_home=None, pass_env=[])
    assert models == [] and not st.installed
