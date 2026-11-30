"""The codex child process layer: staging isolation, the catalog, the writebacks and the sweep.

``codex_step_process`` stages one ``codex app-server`` per step into a private
0700 directory (isolated ``HOME``/``CODEX_HOME``, a 0500 working directory);
these tests pin the staging shape, the ``auth.json``/``models_cache.json``
writebacks to the operator's home and the ``primer-cx`` orphan sweep. The
child is a shell script that ignores the app-server argv and does the test's
business instead.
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
from primer.llm.codex.process import (
    TEMP_PREFIX,
    DISABLE_FEATURES,
    build_clean_catalog,
    codex_step_process,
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
    """A stand-in ``codex`` binary: a shell script that ignores the app-server argv."""
    binary = tmp_path / name
    binary.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    binary.chmod(0o755)
    return str(binary)


# ---- build_clean_catalog ----------------------------------------------------


def test_build_clean_catalog_zeroes_and_disables_the_surfaces():
    raw = json.dumps({
        "models": [
            {
                "slug": "gpt-6.2-sol",
                "context_window": 500000,
                "tool_mode": "code_mode_only",
                "base_instructions": "Built-in Codex prompt",
                "shell_type": "shell",
                "supports_parallel_tool_calls": False,
                "apply_patch_tool_type": "apply_patch",
                "experimental_supported_tools": ["x"],
                "multi_agent_version": "v2",
                "supports_search_tool": True,
                "include_skills_usage_instructions": True,
                "include_apps_usage_instructions": True,
                "include_plugin_usage_instructions": True,
                "node_repl_disabled": False,
                "model_messages": [{"role": "system", "content": "hi"}],
                "extra": "kept",
            },
        ],
    }).encode()
    out = json.loads(build_clean_catalog(raw))
    model = out["models"][0]
    assert model["tool_mode"] == "direct"
    assert model["supports_parallel_tool_calls"] is True
    assert model["base_instructions"] == ""
    assert model["shell_type"] == "disabled"
    assert model["apply_patch_tool_type"] is None
    assert model["experimental_supported_tools"] == []
    assert model["multi_agent_version"] is None
    assert model["supports_search_tool"] is False
    assert model["include_skills_usage_instructions"] is False
    assert model["include_apps_usage_instructions"] is False
    assert model["include_plugin_usage_instructions"] is False
    assert model["node_repl_disabled"] is True
    assert model["model_messages"] is None
    assert model["collaboration_modes"] is None
    assert "collaboration_modes" in DISABLE_FEATURES
    # the untouched fields ride through
    assert model["slug"] == "gpt-6.2-sol"
    assert model["context_window"] == 500000
    assert model["extra"] == "kept"


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[1, 2]",
        b'{"models": {}}',
        b'{"models": null}',
        b'{"models": ["notadict"]}',
        b'{"other": []}',
    ],
)
def test_build_clean_catalog_refuses_bad_documents(raw: bytes):
    assert build_clean_catalog(raw) is None


# ---- codex_step_process staging ----------------------------------------------


async def test_step_process_isolates_home_and_codex_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PRIMER_DB__PASSWORD", "x")
    source = tmp_path / "cxhome"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "old"}', encoding="utf-8")
    binary = _write_binary(tmp_path, 'env > "$HOME/child_env.txt"\npwd >> "$HOME/child_env.txt"\ntouch "$HOME/child_env.done"\nsleep 30\n')
    async with codex_step_process(binary, codex_home=str(source)) as (proc, tmp):
        assert proc.returncode is None
        assert tmp.stat().st_mode & 0o777 == 0o700
        for name, mode in (("home", 0o700), ("codex_home", 0o700), ("cwd", 0o500)):
            sub = tmp / name
            assert sub.is_dir(), name
            assert sub.stat().st_mode & 0o777 == mode, name
        assert json.loads((tmp / "child.json").read_text(encoding="utf-8")) == {
            "pid": proc.pid, "pgid": proc.pid,
        }
        env_file = tmp / "home" / "child_env.txt"
        done_marker = tmp / "home" / "child_env.done"
        for _ in range(200):
            if done_marker.is_file():
                break
            await asyncio.sleep(0.05)
        assert done_marker.is_file(), "the child never recorded its environment"
        text = env_file.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert f"HOME={tmp / 'home'}" in lines
        assert f"CODEX_HOME={tmp / 'codex_home'}" in lines
        assert "PRIMER_DB__PASSWORD=x" not in lines, "the scrubbed env must not carry worker secrets"
        assert lines[-1] == str((tmp / "cwd").resolve()), "the child runs in the staged read-only cwd"
        # the staged Codex home carries exactly the staged files plus primer's config and marker
        staged = {
            p.relative_to(tmp / "codex_home").as_posix()
            for p in (tmp / "codex_home").rglob("*")
            if p.is_file()
        }
        assert staged == {
            "auth.json",
            "config.toml",
            "skills/.system/.codex-system-skills.marker",
        }
        marker = tmp / "codex_home" / "skills" / ".system" / ".codex-system-skills.marker"
        assert marker.read_bytes() == b"v1\n", "an unmarked source home gets the minimal marker"
        config = (tmp / "codex_home" / "config.toml").read_text(encoding="utf-8")
        assert "suppress_unstable_features_warning = true" in config
        assert 'web_search = "disabled"' in config
        assert "include_permissions_instructions = false" in config
        assert "include_environment_context = false" in config
        assert "include_apps_instructions = false" in config
        assert "include_collaboration_mode_instructions = false" in config
        assert "[mcp_servers]" in config
        assert "model_catalog_json" not in config, "no staged models_cache.json, no catalog pointer"
    assert not tmp.exists(), "the staging directory is removed on the way out"
    assert not _alive(proc.pid)


async def test_step_process_points_the_catalog_at_the_sanitized_json(tmp_path: Path):
    source = tmp_path / "cxhome"
    source.mkdir()
    (source / "models_cache.json").write_text(
        json.dumps({"models": [
            {"slug": "gpt-6.2-sol", "context_window": 500000,
             "tool_mode": "code_mode_only", "base_instructions": "Built-in Codex prompt"},
        ]}),
        encoding="utf-8",
    )
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with codex_step_process(binary, codex_home=str(source), sanitize_catalog=True) as (proc, tmp):
        config = (tmp / "codex_home" / "config.toml").read_text(encoding="utf-8")
        prefix = "model_catalog_json = "
        assert next(line for line in config.splitlines() if line.startswith(prefix))
        pointer = json.loads(next(
            line[len(prefix):] for line in config.splitlines() if line.startswith(prefix)
        ))
        catalog = json.loads(Path(pointer).read_text(encoding="utf-8"))
        model = catalog["models"][0]
        assert model["tool_mode"] == "direct"
        assert model["base_instructions"] == ""
    assert not tmp.exists()


async def test_step_process_copies_a_marked_source_skills_dir(tmp_path: Path):
    source = tmp_path / "cxhome"
    marker_src = source / "skills" / ".system"
    marker_src.mkdir(parents=True)
    (marker_src / ".codex-system-skills.marker").write_bytes(b"source-marker\n")
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with codex_step_process(binary, codex_home=str(source)) as (proc, tmp):
        marker = tmp / "codex_home" / "skills" / ".system" / ".codex-system-skills.marker"
        assert marker.read_bytes() == b"source-marker\n"
    assert not tmp.exists()


async def test_step_process_refuses_a_symlinked_source_auth(tmp_path: Path):
    """A planted symlink in the source home never leaves the staging (its target is not copied in)."""
    source = tmp_path / "cxhome"
    source.mkdir()
    outside = tmp_path / "real-auth.json"
    outside.write_text('{"token": "outside"}', encoding="utf-8")
    (source / "auth.json").symlink_to(outside)
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with codex_step_process(binary, codex_home=str(source)) as (proc, tmp):
        assert not (tmp / "codex_home" / "auth.json").exists(), "a symlinked source file is refused"
    assert not tmp.exists()


# ---- the writebacks to the operator's home -----------------------------------


async def test_step_process_syncs_a_refreshed_auth_back_to_the_source_home(tmp_path: Path):
    source = tmp_path / "cxhome"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "old"}', encoding="utf-8")
    binary = _write_binary(tmp_path, 'printf \'{"token": "new"}\' > "$CODEX_HOME/auth.json"\nsleep 30\n')
    async with codex_step_process(binary, codex_home=str(source)) as (proc, tmp):
        staged_auth = tmp / "codex_home" / "auth.json"
        for _ in range(200):
            if b'"new"' in staged_auth.read_bytes():
                break
            await asyncio.sleep(0.05)
        assert b'"new"' in staged_auth.read_bytes(), "the child never refreshed the staged auth"
    assert (source / "auth.json").read_text(encoding="utf-8") == '{"token": "new"}'


async def test_step_process_never_installs_an_invalid_auth_refresh(tmp_path: Path):
    source = tmp_path / "cxhome"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "old"}', encoding="utf-8")
    binary = _write_binary(tmp_path, 'printf "not json" > "$CODEX_HOME/auth.json"\nprintf "ready\n"\nsleep 30\n')
    async with codex_step_process(binary, codex_home=str(source)) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert (source / "auth.json").read_text(encoding="utf-8") == '{"token": "old"}'


async def test_step_process_never_installs_an_unchanged_auth(tmp_path: Path):
    """A staged auth.json the child left byte-for-byte alone is not re-written (no mtime churn)."""
    source = tmp_path / "cxhome"
    source.mkdir()
    (source / "auth.json").write_text('{"token": "old"}', encoding="utf-8")
    before = (source / "auth.json").stat().st_mtime_ns
    binary = _write_binary(tmp_path, "sleep 30\n")
    async with codex_step_process(binary, codex_home=str(source)):
        pass
    assert (source / "auth.json").stat().st_mtime_ns == before


async def test_step_process_leaves_the_home_alone_when_no_auth_was_staged(tmp_path: Path):
    """A home that had no auth.json gets none installed by a login the app-server performs."""
    source = tmp_path / "cxhome"
    source.mkdir()
    binary = _write_binary(tmp_path, 'printf \'{"token": "new"}\' > "$CODEX_HOME/auth.json"\nprintf "ready\n"\nsleep 30\n')
    async with codex_step_process(binary, codex_home=str(source)) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert not (source / "auth.json").exists(), "an auth the app-server created is not the operator's"


async def test_step_process_syncs_a_downloaded_models_cache_back(tmp_path: Path):
    """A models_cache.json the home did NOT have is copied back so the next step's catalog skips a fresh probe."""
    source = tmp_path / "cxhome"
    source.mkdir()
    binary = _write_binary(tmp_path, 'printf \'{"models": []}\' > "$CODEX_HOME/models_cache.json"\nprintf "ready\n"\nsleep 30\n')
    async with codex_step_process(binary, codex_home=str(source)) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert (source / "models_cache.json").read_text(encoding="utf-8") == '{"models": []}'


async def test_step_process_does_not_overwrite_an_existing_models_cache(tmp_path: Path):
    source = tmp_path / "cxhome"
    source.mkdir()
    (source / "models_cache.json").write_text('{"models": ["kept"]}', encoding="utf-8")
    binary = _write_binary(tmp_path, 'printf \'{"models": []}\' > "$CODEX_HOME/models_cache.json"\nprintf "ready\n"\nsleep 30\n')
    async with codex_step_process(binary, codex_home=str(source)) as (proc, _tmp):
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=5) == b"ready\n"
    assert (source / "models_cache.json").read_text(encoding="utf-8") == '{"models": ["kept"]}'


# ---- the primer-cx orphan sweep ----------------------------------------------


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


async def test_sweep_restores_a_read_only_cwd_before_removing(tmp_path: Path):
    """A dead worker's 0500 ``cwd`` subdirectory blocks an rmtree; the sweep restores it to 0700 first."""
    dead = await _dead_pid()
    sleeper = await asyncio.create_subprocess_exec("sleep", "60", **NEW_SESSION)
    try:
        orphan = tmp_path / f"{TEMP_PREFIX}-{dead}-ro"
        orphan.mkdir(mode=0o700)
        (orphan / "cwd").mkdir(mode=0o500)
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
    stray = tmp_path / f"primer-cc-{dead}"
    stray.mkdir()
    other = tmp_path / f"primer-cz-{dead}"
    other.mkdir()
    assert await sweep_orphans(tmp_path) == 0
    assert stray.exists() and other.exists()


async def test_sweep_deletes_a_trusted_dir_without_a_child_json(tmp_path: Path):
    """A trusted dir whose ``child.json`` never exists (a crash between mkdtemp and the
    write) is the NORMAL case: it is rmtree'd WITHOUT a kill and counted as cleaned."""
    dead = await _dead_pid()
    d = tmp_path / f"{TEMP_PREFIX}-{dead}-x"
    d.mkdir(mode=0o700)
    (d / "cwd").mkdir(mode=0o500)
    assert await sweep_orphans(tmp_path) == 1
    assert not d.exists()
