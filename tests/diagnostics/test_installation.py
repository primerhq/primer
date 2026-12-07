"""Tests for installation facts, the data directory rule and copy_installation (self-repair plan, Task 2)."""

from __future__ import annotations

import importlib.metadata
import os
import platform
import subprocess
from pathlib import Path

import pytest

import primer
from primer.api.config import AppConfig, ObservabilityConfig, SelfRepairConfig
from primer.diagnostics import installation
from primer.model.provider import (
    PostgresConfig,
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
)

PKG_ROOT = Path(os.path.dirname(primer.__file__))
_DUMMY_PASSWORD = "s3cr3t-dummy-pw"


def _postgres_config() -> StorageProviderConfig:
    return StorageProviderConfig(
        provider=StorageProviderType.POSTGRES,
        config=PostgresConfig(
            hostname="db.internal",
            port=5432,
            username="primer",
            password=_DUMMY_PASSWORD,
            database="primer",
        ),
    )


def _exists_only_for(*paths: str):
    real = os.path.exists

    def fake(path) -> bool:
        if str(path) in paths:
            return True
        return real(path)

    return fake


def _exists_never_for(*paths: str):
    real = os.path.exists

    def fake(path) -> bool:
        if str(path) in paths:
            return False
        return real(path)

    return fake


class TestDataDir:
    def test_sqlite_storage_gives_the_sqlite_file_directory(self, tmp_path: Path) -> None:
        config = AppConfig(
            db=StorageProviderConfig(
                provider=StorageProviderType.SQLITE,
                config=SqliteConfig(path=tmp_path / "dbdir" / "data.sqlite"),
            )
        )
        assert installation.data_dir(config) == tmp_path / "dbdir"

    def test_no_storage_config_gives_the_default_sqlite_directory(self) -> None:
        # The bootstrap's default is SQLite at ~/.primer/db/data.sqlite, so the
        # directory of that file is the data dir.
        assert installation.data_dir(AppConfig()) == Path.home() / ".primer" / "db"

    def test_non_sqlite_storage_in_the_image_gives_app_data(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(installation, "_APP_DATA_DIR", tmp_path)
        assert installation.data_dir(AppConfig(db=_postgres_config())) == tmp_path

    def test_non_sqlite_storage_falls_back_to_primer_home(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(installation, "_APP_DATA_DIR", tmp_path / "absent")
        assert installation.data_dir(AppConfig(db=_postgres_config())) == Path.home() / ".primer"


class TestCopyInstallation:
    def test_copies_every_file_replaces_and_skips_caches(self, tmp_path: Path) -> None:
        pkg = tmp_path / "src" / "primer"
        (pkg / "sub").mkdir(parents=True)
        (pkg / "sub" / "__pycache__").mkdir()
        (pkg / "__init__.py").write_text("A = 1\n", encoding="utf-8")
        (pkg / "sub" / "mod.py").write_text("B = 2\n", encoding="utf-8")
        (pkg / "sub" / "data.json").write_text("{}", encoding="utf-8")
        (pkg / "sub" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"\x00")
        (pkg / "stale.pyc").write_bytes(b"\x00")
        dest = tmp_path / "clone"
        (dest / "primer" / "sub").mkdir(parents=True)
        (dest / "primer" / "__init__.py").write_text("OLD\n", encoding="utf-8")

        count = installation.copy_installation(package_root=pkg, dest=dest)

        assert count == 3
        assert (dest / "primer" / "__init__.py").read_text(encoding="utf-8") == "A = 1\n"
        assert (dest / "primer" / "sub" / "mod.py").read_text(encoding="utf-8") == "B = 2\n"
        assert (dest / "primer" / "sub" / "data.json").read_text(encoding="utf-8") == "{}"
        assert not (dest / "primer" / "stale.pyc").exists()
        assert not (dest / "primer" / "sub" / "__pycache__").exists()

    def test_stale_files_are_removed_on_recopy(self, tmp_path: Path) -> None:
        pkg = tmp_path / "src" / "primer"
        (pkg / "sub").mkdir(parents=True)
        (pkg / "__init__.py").write_text("A = 1\n", encoding="utf-8")
        (pkg / "sub" / "gone.py").write_text("B = 2\n", encoding="utf-8")
        dest = tmp_path / "clone"

        installation.copy_installation(package_root=pkg, dest=dest)
        (pkg / "sub" / "gone.py").unlink()
        installation.copy_installation(package_root=pkg, dest=dest)

        assert not (dest / "primer" / "sub" / "gone.py").exists()
        assert (dest / "primer" / "__init__.py").read_text(encoding="utf-8") == "A = 1\n"

    def test_skips_symlinked_sources(self, tmp_path: Path) -> None:
        pkg = tmp_path / "src" / "primer"
        pkg.mkdir(parents=True)
        outside = tmp_path / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        (pkg / "__init__.py").write_text("A = 1\n", encoding="utf-8")
        (pkg / "link.txt").symlink_to(outside)
        dest = tmp_path / "clone"

        count = installation.copy_installation(package_root=pkg, dest=dest)

        assert count == 1
        assert not (dest / "primer" / "link.txt").exists()
        assert outside.read_text(encoding="utf-8") == "secret\n"

    def test_refuses_when_the_destination_subtree_is_a_symlink(
        self, tmp_path: Path
    ) -> None:
        pkg = tmp_path / "src" / "primer"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("A = 1\n", encoding="utf-8")
        outside = tmp_path / "outside"
        (outside / "primer").mkdir(parents=True)
        (outside / "primer" / "victim.py").write_text("x\n", encoding="utf-8")
        dest = tmp_path / "clone"
        dest.mkdir()
        (dest / "primer").symlink_to(outside / "primer")

        with pytest.raises(OSError):
            installation.copy_installation(package_root=pkg, dest=dest)

        assert (outside / "primer" / "victim.py").exists()
        assert not (dest / "primer" / "__init__.py").exists()


class TestShape:
    def test_source_when_the_package_root_parent_holds_git(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            os.path, "exists", _exists_never_for("/.dockerenv")
        )
        assert installation.installation_facts(AppConfig()).shape == "source"

    def test_docker_when_dockerenv_exists(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(os.path, "exists", _exists_only_for("/.dockerenv"))
        assert installation.installation_facts(AppConfig()).shape == "docker"

    def test_pip_when_neither_marker_exists(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            os.path,
            "exists",
            _exists_never_for("/.dockerenv", str(PKG_ROOT.parent / ".git")),
        )
        assert installation.installation_facts(AppConfig()).shape == "pip"


class TestCloneRef:
    def test_release_version_gives_the_release_tag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.2.3")
        facts = installation.installation_facts(AppConfig())
        assert facts.version == "1.2.3"
        assert facts.clone_ref == "v1.2.3"

    def test_non_release_version_gives_the_commit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "9.9.9.dev0")
        expected = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=PKG_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        facts = installation.installation_facts(AppConfig())
        assert facts.clone_ref == expected


class TestFacts:
    def test_no_storage_secret_in_model_dump_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(installation, "_APP_DATA_DIR", Path("/absent"))
        facts = installation.installation_facts(AppConfig(db=_postgres_config()))
        dump = facts.model_dump_json()
        assert _DUMMY_PASSWORD not in dump
        assert "db.internal" not in dump
        assert facts.storage_kind == "postgres"

    def test_defaults(self) -> None:
        facts = installation.installation_facts(AppConfig())
        assert facts.version == importlib.metadata.version("primer-ai")
        assert facts.python == platform.python_version()
        assert facts.package_root == str(PKG_ROOT)
        assert facts.upstream_repo == "primerhq/primer"
        assert facts.log_destination == "stdout"
        assert facts.tracing_export is None
        assert facts.metrics_path == "/metrics"
        assert facts.storage_kind == "sqlite"
        assert facts.data_dir == str(Path.home() / ".primer" / "db")
        assert facts.git_commit is None or isinstance(facts.git_commit, str)

    def test_configured_values(self) -> None:
        config = AppConfig(
            log_file=Path("/var/log/primer/server.log"),
            observability=ObservabilityConfig(otlp_endpoint="http://otel:4317"),
            self_repair=SelfRepairConfig(upstream_repo="somebody/fork"),
        )
        facts = installation.installation_facts(config)
        assert facts.log_destination == "/var/log/primer/server.log"
        assert facts.tracing_export == "http://otel:4317"
        assert facts.upstream_repo == "somebody/fork"

    def test_metrics_path_when_metrics_are_disabled(self) -> None:
        config = AppConfig(observability=ObservabilityConfig(metrics_enabled=False))
        assert installation.installation_facts(config).metrics_path == "disabled"

    def test_missing_distribution_gives_unknown_version(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _missing(name: str):
            raise importlib.metadata.PackageNotFoundError(name=name)

        monkeypatch.setattr(importlib.metadata, "version", _missing)
        facts = installation.installation_facts(AppConfig())
        assert facts.version == "unknown"
        # Not a release version, so the clone ref falls back to the commit.
        assert facts.clone_ref == facts.git_commit

    def test_postgres_storage_kind(self) -> None:
        config = AppConfig(db=_postgres_config())
        assert installation.installation_facts(config).storage_kind == "postgres"
