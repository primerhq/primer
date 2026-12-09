"""A configurable primer home (PRIMER_HOME_DIR).

The server and the CLI bootstrap used to hard-code ``~/.primer`` as the
file root under the process HOME, so every local e2e or browser run wrote
workspace and vector files into the machine owner's real home. AppConfig
now carries ``home_dir`` (env ``PRIMER_HOME_DIR``, default ``~/.primer``
so an operator sees no change), the API and CLI bootstrap roots resolve
through it, ``data_dir`` falls back to it, and both e2e bringup scripts
point the server at ``<repo>/tests/.e2e/home`` (git-ignored).
"""
from __future__ import annotations

import socket
from pathlib import Path

import pytest

import primer.common.optional as optional_mod
from primer.api._app_lifespan_phases import run_first_boot_bootstrap
from primer.api.config import AppConfig
from primer.diagnostics.installation import data_dir
from primer.model.provider import (
    PostgresConfig,
    SemanticSearchProvider,
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
)
from primer.model.scheduler import RuntimeMode
from primer.model.workspace import WorkspaceProvider
from primer.storage.sqlite import SqliteStorageProvider

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def test_appconfig_home_dir_defaults_to_the_primer_home_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert AppConfig().home_dir == "~/.primer"
    monkeypatch.setenv("PRIMER_HOME_DIR", "/tmp/some-primer-home")
    assert AppConfig().home_dir == "/tmp/some-primer-home"


@pytest.mark.asyncio
async def test_the_api_bootstrap_seeds_rows_under_the_config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With home_dir set, the seeded local workspace provider's root_path
    and the lance vector path resolve under it, never under the default
    ``~/.primer`` of the process HOME."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    home = tmp_path / "e2e-home"
    home.mkdir()
    cfg = AppConfig(
        runtime_mode=RuntimeMode.API,
        auto_bootstrap=True,
        home_dir=str(home),
        db=StorageProviderConfig(
            provider=StorageProviderType.SQLITE,
            config=SqliteConfig(path=tmp_path / "p.sqlite"),
        ),
    )
    sp = SqliteStorageProvider(cfg.db.config)
    await sp.initialize()
    real = optional_mod._find_spec
    try:
        # The "extras installed" pass: the lance ssp row is seeded too.
        monkeypatch.setattr(
            optional_mod, "_find_spec",
            lambda n, *a, **k: object() if n in ("sentence_transformers", "lancedb")
            else real(n, *a, **k),
        )
        await run_first_boot_bootstrap(cfg, sp)
        default_root = Path.home() / ".primer"
        wp = await sp.get_storage(WorkspaceProvider).get("local")
        assert wp is not None, "the local workspace provider row is missing"
        assert Path(wp.config.root_path).is_relative_to(home), wp.config.root_path
        assert not Path(wp.config.root_path).is_relative_to(default_root)
        lance = await sp.get_storage(SemanticSearchProvider).get("lance")
        assert lance is not None, "the lance ssp row is missing"
        assert Path(lance.config.path).is_relative_to(home), lance.config.path
        assert not Path(lance.config.path).is_relative_to(default_root)
    finally:
        await sp.aclose()


def test_the_cli_bootstrap_root_comes_from_home_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``primer init`` feeds the config's home into the bootstrap root."""
    import primer.bootstrap.runner as runner_mod
    from primer.cli import run_init

    home = tmp_path / "cli-home"
    monkeypatch.setenv("PRIMER_HOME_DIR", str(home))
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "db:\n"
        "  provider: sqlite\n"
        "  config:\n"
        f"    path: {tmp_path / 'cli.sqlite'}\n"
        f"port: {_free_port()}\n",
        encoding="utf-8",
    )

    class _SpyRunner:
        kwargs: dict = {}

        def __init__(self, **kwargs):
            _SpyRunner.kwargs = kwargs

        async def needs_bootstrap(self) -> bool:
            return False

        async def run(self, *, force: bool = False):
            return runner_mod.BootstrapResult()

    monkeypatch.setattr(runner_mod, "BootstrapRunner", _SpyRunner)
    run_init(config=cfg_file, force=False)
    assert _SpyRunner.kwargs["root_dir"] == home, _SpyRunner.kwargs["root_dir"]


def test_data_dir_falls_back_to_home_dir(tmp_path: Path) -> None:
    """The image-data-volume fallback branch uses the config's home."""
    pg = StorageProviderConfig(
        provider=StorageProviderType.POSTGRES,
        config=PostgresConfig(
            hostname="db.internal", port=5432,
            database="primer", username="u", password="p",
        ),
    )
    home = tmp_path / "diag-home"
    home.mkdir()
    assert (
        data_dir(AppConfig(db=pg, home_dir=str(home))) == home
    ), "the fallback ignores home_dir"
    # The default keeps the long-standing behavior.
    assert data_dir(AppConfig(db=pg)) == Path.home() / ".primer"


def test_the_git_collection_cache_root_follows_home_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lifespan installs the git-collection cache root from home_dir
    (configure_git_cache_root at boot), so the sync engine's clone cache and the
    system-collection clone land under the configured home, never the owner's
    ~/.primer."""
    import primer.knowledge.git_source as git_source
    import primer.knowledge.system_collection as sc

    # Order-independent: start from the unconfigured default, restore after.
    monkeypatch.setattr(git_source, "_git_cache_root", None, raising=False)

    # Unconfigured: the long-standing default.
    assert git_source.default_cache_root() == Path.home() / ".primer" / "git-collections"

    home = tmp_path / "e2e-home"
    home.mkdir()
    git_source.configure_git_cache_root(str(home))
    root = git_source.default_cache_root()
    assert root == home / "git-collections", root
    assert not root.is_relative_to(Path.home() / ".primer")
    # The system-collection clone path (system_collection._fetched_wiki_source's
    # default_cache_root() / SYSTEM_COLLECTION_ID) follows the same root.
    repo_dir = sc.default_cache_root() / sc.SYSTEM_COLLECTION_ID
    assert repo_dir.is_relative_to(home), repo_dir


def test_the_bringup_scripts_point_primer_home_under_the_e2e_dir() -> None:
    """Both e2e bringup scripts pin PRIMER_HOME_DIR under tests/.e2e so
    the server's file writes never land in the owner's home."""
    bringup = (ROOT / "scripts" / "e2e" / "bringup.sh").read_text(encoding="utf-8")
    ui_bringup = (ROOT / "scripts" / "e2e" / "ui-bringup.sh").read_text(encoding="utf-8")
    # bringup.sh uses its E2E_DIR idiom ($ROOT/tests/.e2e) for the host
    # server's env; the ui script mounts the same directory into the
    # container.
    assert 'E2E_DIR="$ROOT/tests/.e2e"' in bringup
    assert "PRIMER_HOME_DIR=$E2E_DIR/home" in bringup, \
        "bringup.sh does not set PRIMER_HOME_DIR to the e2e home"
    assert "tests/.e2e/home" in ui_bringup, \
        "ui-bringup.sh does not point at tests/.e2e/home"
    assert "PRIMER_HOME_DIR: /app/tests/.e2e/home" in ui_bringup, \
        "ui-bringup.sh does not set the container's PRIMER_HOME_DIR"
    # The container's file root is bind-mounted from the git-ignored e2e dir,
    # so writes (including the git-collection cache) never leak to the owner.
    assert "./tests/.e2e/home:/app/tests/.e2e/home" in ui_bringup, \
        "ui-bringup.sh does not bind-mount the e2e home into the container"
    # One of the opt-in conditional knobs the compose override carries.
    assert "PRIMER_E2E_AUTH_DISABLED" in ui_bringup, \
        "ui-bringup.sh lost its PRIMER_E2E_AUTH_DISABLED knob"
