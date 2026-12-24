"""Live tests over the REAL home's toolchain layout (ruling 2026-12-10).

The fake-home live tests (test_sandbox_live.py) pin the denial boundary;
this file pins the other side: the toolchains a real host installs under
the user's home actually RUN confined, read-only, while ~/.ssh and the
config stay denied in the same run. A uv-managed python imports
``sqlite3`` (a ``lib-dynload`` module): that is the dylib class the home
deny used to kill with SIGABRT when the toolchain's ``bin/`` was allowed
but its sibling ``lib/`` (libpython, the extension modules) was not, and
the rc 127 "command not found" class when a ``~/.local/bin`` symlink
resolves into the denied home.

Every probe skips where the host lacks the toolchain, so a CI container
runs none of them; the module skips where the platform cannot sandbox.
The policy is the boot-time one (``build_policy`` over the real config),
the workspace root a fresh temp dir, the env the confined one.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from primer.api.config import AppConfig
from primer.workspace.local.confine import (
    ExecIsolation,
    _detect_level,
    build_policy,
    confine,
    confined_env,
    prepare_workspace,
)


#: uv's version directories are named ``cpython-3.12.10-...``; their bin
#: holds the interpreter as ``python3.12`` (plus ``-config`` scripts and
#: ``python``/``python3`` symlinks, which are not separate probes).
_UV_INTERPRETER = re.compile(r"^python3\.\d+(\.\d+)?$")


def _uv_pythons() -> list[Path]:
    root = Path.home() / ".local" / "share" / "uv" / "python"
    if not root.is_dir():
        return []
    return sorted(
        p
        for p in root.glob("*/bin/python3*")
        if p.is_file() and _UV_INTERPRETER.match(p.name)
    )


def _pyenv_pythons() -> list[Path]:
    root = Path.home() / ".pyenv" / "versions"
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*/bin/python3") if p.is_file())


_UV_PYTHONS = _uv_pythons()
_PYENV_PYTHONS = _pyenv_pythons()


@pytest.fixture(scope="module")
def real_home_env(tmp_path_factory):
    """The boot-time policy over the REAL home, a fresh workspace root and
    the confined env (HOME at the per-workspace home, as the spawn points
    apply it)."""
    level = _detect_level()
    if level is ExecIsolation.UNAVAILABLE:
        pytest.skip("this host cannot sandbox (no sandbox-exec, no working bwrap)")
    policy = build_policy(AppConfig())
    root = tmp_path_factory.mktemp("real-home-ws")
    prepare_workspace(root, policy)
    env = confined_env(dict(os.environ), workspace_root=root, policy=policy)
    return policy, root, env


def _run(command: str, real_home_env) -> subprocess.CompletedProcess:
    policy, root, env = real_home_env
    argv = confine(command, workspace_root=root, policy=policy, shell=True)
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=120, env=env, cwd=str(root)
    )


# ---- the home-installed toolchains RUN confined, read-only ------------------------


@pytest.mark.skipif(not _UV_PYTHONS, reason="no uv-managed python under the home")
@pytest.mark.parametrize("interpreter", _UV_PYTHONS, ids=lambda p: p.parent.parent.name)
def test_a_uv_managed_python_runs_confined(interpreter: Path, real_home_env) -> None:
    """The dylib class: the interpreter execs (its venv-style symlink
    target is readable) and loads libpython plus a lib-dynload module."""
    result = _run(f'"{interpreter}" -c "import sqlite3; print(\'ok\')"', real_home_env)
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


@pytest.mark.skipif(
    not _PYENV_PYTHONS, reason="no pyenv build under ~/.pyenv/versions"
)
@pytest.mark.parametrize("interpreter", _PYENV_PYTHONS, ids=lambda p: p.parent.parent.name)
def test_a_pyenv_python_runs_confined(interpreter: Path, real_home_env) -> None:
    result = _run(f'"{interpreter}" -c "import sqlite3; print(\'ok\')"', real_home_env)
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_uv_runs_confined_through_its_local_bin_link(real_home_env) -> None:
    """The rc 127 class: ~/.local/bin/uv is a symlink into the home (a
    pipx venv); the PATH lookup resolves it into the denied home, and the
    narrow root re-allows the tool's own venv."""
    if shutil.which("uv") is None:
        pytest.skip("no uv on PATH")
    result = _run("uv --version", real_home_env)
    assert result.returncode == 0, result.stderr
    assert "uv" in result.stdout


def test_cargo_runs_confined(real_home_env) -> None:
    """The shim second hop: the ~/.cargo/bin shim execs into the
    ~/.rustup toolchain (never the ~/.cargo tree itself)."""
    if shutil.which("cargo") is None:
        pytest.skip("no cargo on PATH")
    result = _run("cargo -V", real_home_env)
    assert result.returncode == 0, result.stderr


def test_node_runs_confined(real_home_env) -> None:
    if shutil.which("node") is None:
        pytest.skip("no node on PATH")
    result = _run("node -v", real_home_env)
    assert result.returncode == 0, result.stderr


# ---- the deny's purpose survives the roots -----------------------------------------


def test_ssh_stays_denied(real_home_env) -> None:
    ssh = Path.home() / ".ssh"
    candidates = sorted(p for p in ssh.iterdir() if p.is_file()) if ssh.is_dir() else []
    if not candidates:
        pytest.skip("no ~/.ssh content to prove the deny with")
    result = _run(f"cat {candidates[0]}", real_home_env)
    assert result.returncode != 0, "a confined command read into ~/.ssh"
    assert result.stdout == ""


def test_the_config_stays_denied(real_home_env) -> None:
    policy, _, _ = real_home_env
    if policy.config_path is None or not policy.config_path.is_file():
        pytest.skip("no config file to prove the deny with")
    result = _run(f"cat {policy.config_path}", real_home_env)
    assert result.returncode != 0, "a confined command read the config"
    assert result.stdout == ""