"""Installation facts, the data directory rule, and the installed-code copy (spec 5.1, plan Task 2).

``installation_facts`` describes the install the agent is running on, with
no secrets: version, Python, install shape, package root, the git commit
and dirty state of a source checkout, the upstream repository and the ref
to clone for this version, where logs go, whether tracing exports, the
metrics endpoint path, the storage kind and the data directory.
``data_dir`` is the one rule every self-repair file uses for its on-disk
home. ``copy_installation`` puts the exact installed code into a sandbox
clone (spec 10.3).
"""

from __future__ import annotations

import importlib.metadata
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

import primer
from primer.api.config import AppConfig
from primer.model.provider import StorageProviderType

#: The image's data volume (the container entrypoint's home for primer data).
_APP_DATA_DIR = Path("/app/data")

#: The embedded-SQLite default the bootstrap applies when no db config is set
#: (primer/api/_app_bootstrap.py), so the facts agree with the effective storage.
_DEFAULT_SQLITE_PATH = Path.home() / ".primer" / "db" / "data.sqlite"

_METRICS_PATH = "/metrics"
_RELEASE_RE = re.compile(r"\d+\.\d+\.\d+")
_GIT_TIMEOUT_SECONDS = 5


class InstallationFacts(BaseModel):
    """What this install is, for the ``diagnostics__installation`` tool.

    Carries the storage kind, never a connection string or credential.
    """

    version: str
    python: str
    shape: Literal["docker", "pip", "source"]
    package_root: str
    git_commit: str | None = None
    git_dirty: bool | None = None
    upstream_repo: str
    clone_ref: str | None = None
    log_destination: str
    tracing_export: str | None = None
    metrics_path: str
    storage_kind: str
    data_dir: str


def data_dir(config: AppConfig) -> Path:
    """The one data-directory rule every self-repair file uses.

    The directory of the SQLite file when storage is SQLite (a config
    without a db block defaults to the bootstrap's embedded SQLite), else
    the image's data volume when it exists and is writable, else the
    config's home (``home_dir``, default ``~/.primer``).
    """
    db = config.db
    if db is None or db.provider == StorageProviderType.SQLITE:
        path = _DEFAULT_SQLITE_PATH if db is None else Path(db.config.path)
        return path.expanduser().parent
    if _APP_DATA_DIR.is_dir() and os.access(_APP_DATA_DIR, os.W_OK):
        return _APP_DATA_DIR
    return Path(config.home_dir).expanduser()


def copy_installation(*, package_root: Path, dest: Path) -> int:
    """Copy the installed package into a sandbox clone at ``dest/primer``.

    Replaces ``dest/primer`` with an exact copy of the package (code and
    data). Existing files are overwritten and files that the package no
    longer has are removed; ``__pycache__`` directories and ``*.pyc`` files
    and symlinked sources are skipped. Returns the number of files copied.
    Refuses with an ``OSError`` when ``dest/primer`` is a symlink or
    resolves outside ``dest``, so nothing outside that subtree is removed.
    """
    target = dest / "primer"
    if target.is_symlink():
        raise OSError(f"refusing to replace {target}: it is a symlink")
    if target.exists() and target.resolve().parent != dest.resolve():
        raise OSError(f"refusing to replace {target}: it resolves outside {dest}")
    if target.exists():
        shutil.rmtree(target)
    copied = 0
    for source in sorted(package_root.rglob("*")):
        if not source.is_file() or source.is_symlink():
            continue
        relative = source.relative_to(package_root)
        if "__pycache__" in relative.parts or source.suffix == ".pyc":
            continue
        out = target / relative
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, out)
        copied += 1
    return copied


def _install_shape(package_root: Path) -> str:
    if os.path.exists("/.dockerenv"):
        return "docker"
    if os.path.exists(package_root.parent / ".git"):
        return "source"
    return "pip"


def installed_version() -> str:
    try:
        return importlib.metadata.version("primer-ai")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _git_facts(package_root: Path) -> tuple[str | None, bool | None]:
    """The commit and dirty state of the tree, or (None, None) when unknown."""
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=package_root,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if commit.returncode != 0 or not commit.stdout.strip():
            return None, None
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=package_root,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if status.returncode != 0:
            return commit.stdout.strip(), None
        return commit.stdout.strip(), bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None, None


def _clone_ref(version: str, git_commit: str | None) -> str | None:
    """The ref to clone for this version: the release tag for a release, else the commit when known."""
    if _RELEASE_RE.fullmatch(version):
        return f"v{version}"
    return git_commit


def installation_facts(config: AppConfig) -> InstallationFacts:
    """Describe this install without secrets (spec 5.1)."""
    package_root = Path(os.path.dirname(primer.__file__))
    version = installed_version()
    git_commit, git_dirty = _git_facts(package_root)
    observability = config.observability
    return InstallationFacts(
        version=version,
        python=platform.python_version(),
        shape=_install_shape(package_root),
        package_root=str(package_root),
        git_commit=git_commit,
        git_dirty=git_dirty,
        upstream_repo=config.self_repair.upstream_repo,
        clone_ref=_clone_ref(version, git_commit),
        log_destination=(
            str(config.log_file) if config.log_file is not None else "stdout"
        ),
        tracing_export=observability.otlp_endpoint,
        metrics_path=(
            _METRICS_PATH
            if observability.enabled and observability.metrics_enabled
            else "disabled"
        ),
        storage_kind=(
            config.db.provider.value if config.db is not None else "sqlite"
        ),
        data_dir=str(data_dir(config)),
    )
