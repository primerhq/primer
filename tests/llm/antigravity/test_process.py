"""The antigravity child process layer: staging isolation, the writebacks and the sweep.

``antigravity_step_process`` stages one ``agy`` step per model turn into a
private 0700 directory (an isolated ``HOME`` with only the operator's
antigravity-cli state, a read-only 0500 working directory carrying the step
agent markdown and the tool gate); these tests pin the staging shape, the
``oauth_creds.json``/``jetski_state.pbtxt`` writebacks to the operator's
home and the ``primer-ag`` orphan sweep. The child is a shell script that
does the test's business instead of speaking ``stream-json``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from primer.common.process_group import NEW_SESSION, kill_process_group
from primer.llm.antigravity.process import (
    TEMP_PREFIX,
    antigravity_child_env,
    antigravity_step_process,
    build_step_agent_markdown,
    build_step_hooks,
    resolve_source_gemini_home,
    sweep_orphans,
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _dead_pid() -> int:
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
    await proc.wait()
    return proc.pid


def _write_binary(tmp_path: Path, body: str, name: str = "child.sh") -> str:
    """A stand-in ``agy`` binary: a shell script that ignores the step argv."""
    binary = tmp_path / name
    binary.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    binary.chmod(0o755)
    return str(binary)


def _source_home(source: Path) -> None:
    """The operator's gemini home: every staged file as a regular file."""
    (source / "antigravity-cli").mkdir(parents=True)
    (source / "oauth_creds.json").write_text('{"token": "old"}', encoding="utf-8")
    (source / "google_accounts.json").write_text("[]", encoding="utf-8")
    (source / "state.json").write_text("{}", encoding="utf-8")
    (source / "antigravity-cli" / "jetski_state.pbtxt").write_text("state", encoding="utf-8")
    (source / "antigravity-cli" / "installation_id").write_text("id-1", encoding="utf-8")
    (source / "antigravity-cli" / "settings.json").write_text("{}", encoding="utf-8")


# ---- resolve_source_gemini_home ----------------------------------------------


def test_resolve_source_gemini_home_explicit_path(tmp_path: Path):
    got = resolve_source_gemini_home(str(tmp_path / "ag"))
    assert got == tmp_path / "ag"


def test_resolve_source_gemini_home_expands_tilde():
    got = resolve_source_gemini_home("~/.gemini-custom")
    assert got == Path.home() / ".gemini-custom"


def test_resolve_source_gemini_home_falls_back_to_the_env_home():
    got = resolve_source_gemini_home(None, env={"HOME": "/tmp/worker-home"})
    assert got == Path("/tmp/worker-home") / ".gemini"
    # an empty configured value is the fallback too
    got = resolve_source_gemini_home("   ", env={"HOME": "/tmp/worker-home"})
    assert got == Path("/tmp/worker-home") / ".gemini"


def test_resolve_source_gemini_home_without_a_home_env():
    got = resolve_source_gemini_home(None, env={})
    assert got == Path.home() / ".gemini"


# ---- antigravity_child_env -----------------------------------------------------


def test_child_env_scrubs_worker_secrets_and_forwards_pass_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-worker-secret")
    monkeypatch.setenv("PRIMER_DB__PASSWORD", "pw")
    monkeypatch.setenv("FAKE_AGY_MODELS", "custom")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/42")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/42/bus")
    env = antigravity_child_env(["FAKE_AGY_MODELS"], fake_home=tmp_path / "home")
    assert env["HOME"] == str(tmp_path / "home"), "the child authenticates from the staging"
    assert env["FAKE_AGY_MODELS"] == "custom", "the allowlisted name rides through"
    assert "OPENAI_API_KEY" not in env, "a worker secret must not reach the child"
    assert "PRIMER_DB__PASSWORD" not in env, "a worker secret must not reach the child"
    assert env["XDG_RUNTIME_DIR"] == "/run/user/42", "the keyring's runtime dir is forwarded"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/42/bus", "the session bus is forwarded"


def test_child_env_passes_only_set_names(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("FAKE_AGY_MODELS", raising=False)
    env = antigravity_child_env(["FAKE_AGY_MODELS"])
    assert "FAKE_AGY_MODELS" not in env, "an unset allowlisted name is not invented"


def test_child_env_derives_the_bus_address_from_the_runtime_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    (xdg / "bus").touch()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    env = antigravity_child_env([])
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={xdg / 'bus'}"


def test_child_env_invents_nothing_without_a_reachable_bus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    env = antigravity_child_env([])
    assert "DBUS_SESSION_BUS_ADDRESS" not in env, "no bus socket, no invented address"


# ---- antigravity_step_process staging ------------------------------------------


async def test_step_process_isolates_home_and_stages_the_gate(tmp_path: Path):
    source = tmp_path / "gemini_home"
    _source_home(source)
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="be terse",
        gemini_home=str(source),
        mcp_url="http://127.0.0.1:9/ag-bridge",
    ) as (proc, tmp):
        assert proc.returncode is None
        assert tmp.stat().st_mode & 0o777 == 0o700
        for name, mode in (("home", 0o700), ("cwd", 0o500)):
            sub = tmp / name
            assert sub.is_dir(), name
            assert sub.stat().st_mode & 0o777 == mode, name
        assert json.loads((tmp / "child.json").read_text(encoding="utf-8")) == {
            "pid": proc.pid, "pgid": proc.pid,
        }
        staged = {
            p.relative_to(tmp / "home" / ".gemini").as_posix()
            for p in (tmp / "home" / ".gemini").rglob("*")
            if p.is_file()
        }
        assert staged == {
            "oauth_creds.json",
            "google_accounts.json",
            "state.json",
            "antigravity-cli/jetski_state.pbtxt",
            "antigravity-cli/installation_id",
            "antigravity-cli/settings.json",
            "config/mcp_config.json",
        }, "only the operator's antigravity state and the bridge config are staged"
        for name, mode in (
            ("oauth_creds.json", 0o600),
            ("state.json", 0o600),
            ("antigravity-cli/jetski_state.pbtxt", 0o600),
            ("antigravity-cli/settings.json", 0o600),
        ):
            path = tmp / "home" / ".gemini" / name
            assert path.stat().st_mode & 0o777 == mode, name
        # the non-secret files are staged at their umask-derived modes (not
        # pinned), and are never installed at 0600
        for name in ("google_accounts.json", "antigravity-cli/installation_id"):
            path = tmp / "home" / ".gemini" / name
            assert path.stat().st_mode & 0o777 != 0o600, name
        assert (tmp / "home" / ".gemini" / "oauth_creds.json").read_text(encoding="utf-8") == '{"token": "old"}'
        mcp = json.loads((tmp / "home" / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        assert mcp == {"mcpServers": {"p": {"url": "http://127.0.0.1:9/ag-bridge"}}}
        agent_md = (tmp / "cwd" / ".agents" / "agents" / "primer-step" / "agent.md").read_text(encoding="utf-8")
        assert agent_md == build_step_agent_markdown("be terse")
        assert "excludeDefaultComponents: true" in agent_md
        assert "inheritCustomizations: true" in agent_md
        assert "inheritMcp: true" in agent_md
        assert "be terse" in agent_md
        hooks = json.loads((tmp / "cwd" / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        assert hooks == build_step_hooks()
        # the working directory tree is read-only BEFORE the spawn
        assert (tmp / "cwd").stat().st_mode & 0o777 == 0o500
        assert (tmp / "cwd" / ".agents").stat().st_mode & 0o777 == 0o500
        assert (tmp / "cwd" / ".agents" / "hooks.json").stat().st_mode & 0o777 == 0o400
    assert not tmp.exists(), "the staging directory is removed on the way out"
    assert not _alive(proc.pid)


async def test_step_process_without_a_bridge_writes_an_empty_mcp_config(tmp_path: Path):
    source = tmp_path / "gemini_home"
    source.mkdir()
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
    ) as (proc, tmp):
        mcp = json.loads((tmp / "home" / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        assert mcp == {"mcpServers": {}}
    assert not tmp.exists()


async def test_step_process_refuses_a_symlinked_source_file(tmp_path: Path):
    """A planted symlink in the source home never leaves the staging (its target is not copied in)."""
    source = tmp_path / "gemini_home"
    source.mkdir()
    outside = tmp_path / "real-creds.json"
    outside.write_text('{"token": "outside"}', encoding="utf-8")
    (source / "oauth_creds.json").symlink_to(outside)
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
    ) as (proc, tmp):
        assert not (tmp / "home" / ".gemini" / "oauth_creds.json").exists(), "a symlinked source file is refused"
        # the step still runs: only the unsafe file is refused
        assert proc.returncode is None
    assert not tmp.exists()


async def test_step_process_cleans_up_on_exception(tmp_path: Path):
    source = tmp_path / "gemini_home"
    source.mkdir()
    binary = _write_binary(tmp_path, "sleep 30\n")
    with pytest.raises(RuntimeError, match="boom"):
        async with antigravity_step_process(
            binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
        ) as (proc, tmp):
            raise RuntimeError("boom")
    assert not tmp.exists(), "the staging directory is removed on an error"
    assert not _alive(proc.pid), "the child group is killed on an error"


# ---- the writebacks to the operator's home --------------------------------------


async def test_step_process_syncs_a_refreshed_oauth_back_to_the_source_home(tmp_path: Path):
    source = tmp_path / "gemini_home"
    source.mkdir()
    (source / "oauth_creds.json").write_text('{"token": "old"}', encoding="utf-8")
    binary = _write_binary(
        tmp_path,
        "printf '{\"token\": \"new\"}' > \"$HOME/.gemini/oauth_creds.json\"\n"
        "echo ready\n"
        "sleep 30\n",
    )
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
    ) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert (source / "oauth_creds.json").read_text(encoding="utf-8") == '{"token": "new"}'


async def test_step_process_syncs_a_refreshed_jetski_state_back(tmp_path: Path):
    source = tmp_path / "gemini_home"
    (source / "antigravity-cli").mkdir(parents=True)
    (source / "antigravity-cli" / "jetski_state.pbtxt").write_text("old-state", encoding="utf-8")
    binary = _write_binary(
        tmp_path,
        "printf 'new-state' > \"$HOME/.gemini/antigravity-cli/jetski_state.pbtxt\"\n"
        "echo ready\n"
        "sleep 30\n",
    )
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
    ) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert (source / "antigravity-cli" / "jetski_state.pbtxt").read_text(encoding="utf-8") == "new-state"


async def test_step_process_never_installs_an_invalid_oauth_refresh(tmp_path: Path):
    """A refreshed oauth_creds.json that is not valid JSON is never installed."""
    source = tmp_path / "gemini_home"
    source.mkdir()
    (source / "oauth_creds.json").write_text('{"token": "old"}', encoding="utf-8")
    binary = _write_binary(
        tmp_path,
        "printf 'not json' > \"$HOME/.gemini/oauth_creds.json\"\n"
        "echo ready\n"
        "sleep 30\n",
    )
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
    ) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert (source / "oauth_creds.json").read_text(encoding="utf-8") == '{"token": "old"}'


async def test_step_process_leaves_the_home_alone_when_no_file_was_staged(tmp_path: Path):
    """A home that had no oauth_creds.json gets none installed by a login the CLI performs."""
    source = tmp_path / "gemini_home"
    source.mkdir()
    binary = _write_binary(
        tmp_path,
        "printf '{\"token\": \"new\"}' > \"$HOME/.gemini/oauth_creds.json\"\n"
        "echo ready\n"
        "sleep 30\n",
    )
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
    ) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert not (source / "oauth_creds.json").exists(), "a file the CLI created is not the operator's"


async def test_step_process_never_installs_an_unchanged_file(tmp_path: Path):
    """A staged file the child left byte-for-byte alone is not re-written (no mtime churn)."""
    source = tmp_path / "gemini_home"
    (source / "antigravity-cli").mkdir(parents=True)
    (source / "antigravity-cli" / "jetski_state.pbtxt").write_text("state", encoding="utf-8")
    before = (source / "antigravity-cli" / "jetski_state.pbtxt").stat().st_mtime_ns
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with antigravity_step_process(
        binary, argv=[binary], agent_markdown="x", gemini_home=str(source),
    ):
        pass
    assert (source / "antigravity-cli" / "jetski_state.pbtxt").stat().st_mtime_ns == before


# ---- the primer-ag orphan sweep --------------------------------------------------


async def test_sweep_kills_orphans_of_dead_workers(tmp_path: Path):
    dead = await _dead_pid()
    sleeper = await asyncio.create_subprocess_exec("sleep", "60", **NEW_SESSION)
    try:
        orphan = tmp_path / f"{TEMP_PREFIX}-{dead}-x"
        orphan.mkdir(mode=0o700)
        (orphan / "child.json").write_text(
            json.dumps({"pid": sleeper.pid, "pgid": sleeper.pid}), encoding="utf-8"
        )
        assert await sweep_orphans(tmp_path) == 1
        assert not orphan.exists()
        await asyncio.wait_for(sleeper.wait(), timeout=2)
    finally:
        await kill_process_group(sleeper)


async def test_sweep_cleans_a_dead_worker_even_with_a_read_only_cwd(tmp_path: Path):
    """A dead worker's 0500 ``cwd`` subdirectory blocks an rmtree; the sweep restores it to 0700 first."""
    dead = await _dead_pid()
    sleeper = await asyncio.create_subprocess_exec("sleep", "60", **NEW_SESSION)
    try:
        orphan = tmp_path / f"{TEMP_PREFIX}-{dead}-ro"
        orphan.mkdir(mode=0o700)
        (orphan / "cwd").mkdir(mode=0o700)
        (orphan / "cwd" / ".agents").mkdir(mode=0o700)
        (orphan / "cwd" / ".agents" / "hooks.json").write_text("{}", encoding="utf-8")
        # read-only AFTER the tree is in place (a 0500 dir cannot be written into)
        os.chmod(orphan / "cwd" / ".agents" / "hooks.json", 0o400)
        os.chmod(orphan / "cwd" / ".agents", 0o500)
        os.chmod(orphan / "cwd", 0o500)
        (orphan / "child.json").write_text(
            json.dumps({"pid": sleeper.pid, "pgid": sleeper.pid}), encoding="utf-8"
        )
        assert await sweep_orphans(tmp_path) == 1
        assert not orphan.exists(), "the 0500 cwd must be chmodded so the shared sweep can remove the dir"
        await asyncio.wait_for(sleeper.wait(), timeout=2)
    finally:
        await kill_process_group(sleeper)


async def test_sweep_leaves_live_workers_alone(tmp_path: Path):
    live = tmp_path / f"{TEMP_PREFIX}-{os.getpid()}-keep"
    live.mkdir(mode=0o700)
    (live / "child.json").write_text(
        json.dumps({"pid": os.getpid(), "pgid": os.getpid()}), encoding="utf-8"
    )
    assert await sweep_orphans(tmp_path) == 0
    assert live.exists()


async def test_sweep_ignores_foreign_directories(tmp_path: Path):
    dead = await _dead_pid()
    cx = tmp_path / f"primer-cx-{dead}"
    cx.mkdir()
    cc = tmp_path / f"primer-cc-{dead}"
    cc.mkdir()
    other = tmp_path / f"primer-az-{dead}"
    other.mkdir()
    assert await sweep_orphans(tmp_path) == 0
    assert cx.exists() and cc.exists() and other.exists()


async def test_sweep_deletes_a_trusted_dir_without_a_child_json(tmp_path: Path):
    """A trusted dir whose ``child.json`` never exists (a crash between mkdtemp and the
    write) is the NORMAL case: it is rmtree'd WITHOUT a kill and counted as cleaned."""
    dead = await _dead_pid()
    d = tmp_path / f"{TEMP_PREFIX}-{dead}-x"
    d.mkdir(mode=0o700)
    (d / "cwd").mkdir(mode=0o500)
    assert await sweep_orphans(tmp_path) == 1
    assert not d.exists()
