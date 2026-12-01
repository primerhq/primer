"""runtime_status and discover_models for the agy CLI on this host.

Only the facts a worker can verify locally come back (installed, version,
logged in, meets minimum): the CLI's ``models`` output carries account
details (an email), and none of them may reach the result. The models probe
reduces the CLI's table to ``{"name": <id>}`` entries (deduplicated, no
invented ``context_length``).
"""

from __future__ import annotations

import socket
from dataclasses import asdict
from pathlib import Path

import pytest

from primer.llm.antigravity.status import (
    discover_models,
    parse_models_output,
    runtime_status,
)

from tests.llm.antigravity.fake_agy import fake_agy  # noqa: F401  (fixture)


# ---- parse_models_output -------------------------------------------------------


def test_parse_models_output_reads_the_realistic_table():
    text = (
        "Available models:\n"
        "gemini-4-neon-high             Gemini 4 Neon (High)\n"
        "gemini-3.8-flash-low           Gemini 3.8 Flash (Low)\n"
    )
    assert parse_models_output(text) == [
        {"name": "gemini-4-neon-high"},
        {"name": "gemini-3.8-flash-low"},
    ]


def test_parse_models_output_ignores_ansi_codes_and_crl_spinner_fragments():
    text = (
        "\x1b[1mFetching models...\r\x1b[0mLoading...\r"
        "\x1b[32mgemini-4-neon-high\x1b[0m           Gemini 4 Neon (High)\n"
        "gemini-3.8-flash-low Gemini 3.8 Flash (Low)\n"
    )
    assert parse_models_output(text) == [
        {"name": "gemini-4-neon-high"},
        {"name": "gemini-3.8-flash-low"},
    ]


def test_parse_models_output_drops_headers_progress_and_blank_lines():
    text = "Available models:\n\nFetching more...\n  \nno id here\n"
    assert parse_models_output(text) == []


def test_parse_models_output_accepts_single_token_rows():
    """A test double that prints bare ids: one token per row is a model row."""
    assert parse_models_output("gemini-4-neon-high\nsonnet-4\nclassic\n") == [
        {"name": "gemini-4-neon-high"},
        {"name": "sonnet-4"},
        {"name": "classic"},
    ]
    # but a bare UPPERCASE word (a header) is not a model id
    assert parse_models_output("AVAILABLE MODELS:\n") == []


def test_parse_models_output_deduplicates_in_order_and_invents_no_context_length():
    text = (
        "gemini-4-neon-high             Gemini 4 Neon (High)\n"
        "gemini-4-neon-high             Gemini 4 Neon (High) again\n"
        "gemini-3.8-flash-low           Gemini 3.8 Flash (Low)\n"
    )
    models = parse_models_output(text)
    assert models == [
        {"name": "gemini-4-neon-high"},
        {"name": "gemini-3.8-flash-low"},
    ]
    for model in models:
        assert set(model) == {"name"}, "no invented context_length: the CLI prints none"


# ---- runtime_status / discover_models -------------------------------------------


async def test_status_reads_version_and_login(fake_agy: str, tmp_path: Path):
    s = await runtime_status(
        fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=["FAKE_AGY_VERSION"],
    )
    assert (s.installed, s.version, s.logged_in, s.meets_minimum) == (True, "1.5.20", True, True)
    assert s.host == socket.gethostname()


async def test_status_retains_zero_account_details(fake_agy: str, tmp_path: Path):
    """The double's logged-in line carries a fake email; the status holds none of it."""
    s = await runtime_status(fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=[])
    assert set(asdict(s)) == {"host", "installed", "version", "logged_in", "meets_minimum"}
    blob = repr(asdict(s))
    assert "ops@example.com" not in blob
    assert "Signed in" not in blob


async def test_status_logged_out(fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FAKE_AGY_NOT_LOGGED_IN", "1")
    s = await runtime_status(
        fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=["FAKE_AGY_NOT_LOGGED_IN"],
    )
    assert (s.installed, s.logged_in, s.meets_minimum) == (True, False, True)


async def test_status_below_minimum_version(fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.4.9")
    s = await runtime_status(
        fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=["FAKE_AGY_VERSION"],
    )
    assert (s.installed, s.version, s.meets_minimum) == (True, "1.4.9", False)


async def test_status_missing_binary():
    s = await runtime_status("/nonexistent/agy", pass_env=[])
    assert (s.installed, s.version, s.logged_in, s.meets_minimum) == (False, None, False, False)


async def test_discover_models_logged_in(fake_agy: str, tmp_path: Path):
    models, st = await discover_models(
        fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=[],
    )
    assert models == [
        {"name": "gemini-4-neon-high"},
        {"name": "gemini-3.8-flash-low"},
    ]
    assert st.installed and st.meets_minimum and st.logged_in


async def test_discover_models_uses_the_configured_table(
    fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(
        "FAKE_AGY_MODELS",
        "Available models:\n"
        "custom-1-alpha                 Custom 1 (Alpha)\n"
        "custom-1-alpha                 Custom 1 (Alpha)\n"
        "custom-2-beta                  Custom 2 (Beta)\n",
    )
    models, _st = await discover_models(
        fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=["FAKE_AGY_MODELS"],
    )
    assert models == [{"name": "custom-1-alpha"}, {"name": "custom-2-beta"}]


async def test_discover_models_fails_cleanly_when_logged_out(
    fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("FAKE_AGY_LOGGED_IN", "0")
    models, st = await discover_models(
        fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=["FAKE_AGY_LOGGED_IN"],
    )
    assert models == []
    assert st.installed and st.meets_minimum and not st.logged_in


async def test_discover_models_fails_cleanly_when_below_minimum(
    fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.4.9")
    models, st = await discover_models(
        fake_agy, gemini_home=str(tmp_path / "aghome"), pass_env=["FAKE_AGY_VERSION"],
    )
    assert models == []
    assert st.installed and not st.meets_minimum


async def test_discover_models_missing_binary_is_empty():
    models, st = await discover_models("/nonexistent/agy", pass_env=[])
    assert models == [] and not st.installed
