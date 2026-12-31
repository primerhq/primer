"""Unit tests for primer.api.config.AppConfig (post-SQLite reshape)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

import primer.api.config as config_module
from primer.api.config import AppConfig, local_url, resolved_advertise_url, uvicorn_options
from primer.model.except_ import ConfigError
from primer.model.provider import (
    PoolConfig,
    PostgresConfig,
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
)
from primer.model.scheduler import (
    InMemorySchedulerConfig,
    PostgresSchedulerConfig,
    RuntimeMode,
    SchedulerProviderConfig,
    SchedulerProviderType,
    WorkerConfig,
)
from tests.runner._primer import certificates

# Repo root resolved once; used by the config.example.yaml guard below.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_EXAMPLE = _REPO_ROOT / "config.example.yaml"


class TestZeroConfigDefaults:
    def test_all_defaults_construct_without_any_input(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No PRIMER_* env vars, no TOML, no init args.
        for var in (
            "PRIMER_DB__PROVIDER", "PRIMER_CONFIG_PATH",
        ):
            monkeypatch.delenv(var, raising=False)
        cfg = AppConfig()
        assert cfg.db is None
        assert cfg.scheduler is None
        # Loopback by default; a reachable bind is a deliberate
        # operator choice (PRIMER_HOST or config), not the default.
        assert cfg.host == "127.0.0.1"
        assert cfg.port == 8000
        # The pip default agrees with the container entrypoint
        # and config.example.yaml (info).
        assert cfg.log_level == "info"
        assert cfg.runtime_mode == RuntimeMode.API_PLUS_WORKER

    def test_self_repair_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No PRIMER_SELF_REPAIR__* env vars: the three defaults stand.
        for var in (
            "PRIMER_SELF_REPAIR__UPSTREAM_REPO",
            "PRIMER_SELF_REPAIR__LOG_BUFFER_RECORDS",
            "PRIMER_SELF_REPAIR__SPAN_BUFFER_SPANS",
        ):
            monkeypatch.delenv(var, raising=False)
        cfg = AppConfig()
        assert cfg.self_repair.upstream_repo == "primerhq/primer"
        assert cfg.self_repair.log_buffer_records == 5000
        assert cfg.self_repair.span_buffer_spans == 2000


class TestDbField:
    def test_db_accepts_sqlite(self, tmp_path: Path) -> None:
        cfg = AppConfig(
            db=StorageProviderConfig(
                provider=StorageProviderType.SQLITE,
                config=SqliteConfig(path=tmp_path / "data.sqlite"),
            )
        )
        assert cfg.db is not None
        assert cfg.db.provider == StorageProviderType.SQLITE

    def test_db_accepts_postgres(self) -> None:
        from primer.model.provider import PoolConfig

        cfg = AppConfig(
            db=StorageProviderConfig(
                provider=StorageProviderType.POSTGRES,
                config=PostgresConfig(
                    hostname="h", username="u", password="p", database="d",
                    pool=PoolConfig(),
                ),
            )
        )
        assert cfg.db is not None
        assert cfg.db.provider == StorageProviderType.POSTGRES

    def test_db_from_nested_env_vars(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PRIMER_DB__PROVIDER", "sqlite")
        monkeypatch.setenv(
            "PRIMER_DB__CONFIG__PATH", str(tmp_path / "x.sqlite"),
        )
        cfg = AppConfig()
        assert cfg.db is not None
        assert cfg.db.provider == StorageProviderType.SQLITE
        assert cfg.db.config.path == tmp_path / "x.sqlite"  # type: ignore[union-attr]


class TestDocsUrl:
    def test_default_points_at_the_docs_site(self) -> None:
        cfg = AppConfig()
        # The console 'Docs' link lands on the docs landing page, not the
        # site root (the marketing homepage).
        assert cfg.docs_url == "https://primerhq.github.io/docs/"

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRIMER_DOCS_URL", "https://docs.example.com/")
        cfg = AppConfig()
        assert cfg.docs_url == "https://docs.example.com/"


class TestBindHost:
    """The bind host defaults to loopback and PRIMER_HOST overrides it."""

    def test_default_is_loopback(self) -> None:
        cfg = AppConfig()
        assert cfg.host == "127.0.0.1"

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRIMER_HOST", "0.0.0.0")
        cfg = AppConfig()
        assert cfg.host == "0.0.0.0"


class _FakeUdpSocket:
    """Stands in for the UDP socket resolved_advertise_url opens, so no test needs a network."""

    address = "10.1.2.3"
    error: OSError | None = None
    connected_to: list[tuple[str, int]] = []

    def __init__(self, *args: object) -> None:
        pass

    def __enter__(self) -> "_FakeUdpSocket":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def connect(self, target: tuple[str, int]) -> None:
        if self.error is not None:
            raise self.error
        _FakeUdpSocket.connected_to.append(target)

    def getsockname(self) -> tuple[str, int]:
        return (self.address, 54321)


class TestResolvedAdvertiseUrl:
    """owner_url another primer process dials."""

    def test_the_setting_wins_when_given(self) -> None:
        cfg = AppConfig(advertise_url="https://primer.example.com", host="0.0.0.0")
        assert resolved_advertise_url(cfg) == "https://primer.example.com"

    @pytest.mark.parametrize(
        "host, expected",
        [
            ("127.0.0.1", "http://127.0.0.1:9000"),
            ("localhost", "http://localhost:9000"),
            ("::1", "http://[::1]:9000"),
            ("10.0.0.5", "http://10.0.0.5:9000"),
        ],
    )
    def test_a_specific_host_is_advertised_as_it_is(self, host: str, expected: str) -> None:
        assert resolved_advertise_url(AppConfig(host=host, port=9000)) == expected

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", ""])
    def test_a_wildcard_bind_advertises_the_address_used_to_reach_others(
        self, host: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_FakeUdpSocket, "connected_to", [])
        monkeypatch.setattr(config_module.socket, "socket", _FakeUdpSocket)

        assert resolved_advertise_url(AppConfig(host=host, port=9000)) == "http://10.1.2.3:9000"
        assert _FakeUdpSocket.connected_to == [("192.0.2.1", 9)]

    def test_a_wildcard_bind_with_no_route_falls_back_to_the_host_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_FakeUdpSocket, "error", OSError("no route"))
        monkeypatch.setattr(config_module.socket, "socket", _FakeUdpSocket)
        monkeypatch.setattr(config_module.socket, "gethostname", lambda: "primer-host")

        assert resolved_advertise_url(AppConfig(host="0.0.0.0", port=9000)) == "http://primer-host:9000"


class TestLocalUrl:
    """The address a process reaches itself on: loopback for a wildcard bind."""

    @pytest.mark.parametrize(
        "host, expected",
        [
            ("0.0.0.0", "http://127.0.0.1:9000"),
            ("", "http://127.0.0.1:9000"),
            ("::", "http://[::1]:9000"),
            ("127.0.0.1", "http://127.0.0.1:9000"),
            ("::1", "http://[::1]:9000"),
            ("10.0.0.5", "http://10.0.0.5:9000"),
            ("localhost", "http://localhost:9000"),
        ],
    )
    def test_the_address(self, host: str, expected: str) -> None:
        cfg = AppConfig(host=host, port=9000, advertise_url="https://primer.example.com")
        assert local_url(cfg) == expected


class TestAdvertiseUrlSetting:
    """advertise_url is dialled by other processes, so it takes the same shape as public_url."""

    @pytest.mark.parametrize("value", ["", "ftp://x", "not a url", "https://x?a=1", "https://x#f"])
    def test_a_value_that_is_not_an_http_url_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError, match="advertise_url must be an absolute http"):
            AppConfig(advertise_url=value)

    def test_a_trailing_slash_is_dropped(self) -> None:
        assert AppConfig(advertise_url="https://primer.example.com/").advertise_url == "https://primer.example.com"

    def test_public_url_still_names_itself(self) -> None:
        with pytest.raises(ValueError, match="public_url must be an absolute http"):
            AppConfig(public_url="ftp://x")


class TestRuntimeModeAndScheduler:
    def test_default_runtime_mode_is_api_plus_worker(self) -> None:
        cfg = AppConfig()
        assert cfg.runtime_mode == RuntimeMode.API_PLUS_WORKER

    def test_scheduler_default_is_none(self) -> None:
        cfg = AppConfig()
        assert cfg.scheduler is None

    def test_can_set_scheduler_explicitly(self) -> None:
        cfg = AppConfig(
            scheduler=SchedulerProviderConfig(
                provider=SchedulerProviderType.IN_MEMORY,
                config=InMemorySchedulerConfig(),
            ),
            worker=WorkerConfig(concurrency=4),
        )
        assert cfg.scheduler is not None
        assert cfg.scheduler.provider == SchedulerProviderType.IN_MEMORY
        assert cfg.worker.concurrency == 4

    def test_env_only_provider_defaults_the_postgres_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PRIMER_SCHEDULER__PROVIDER alone (no config key) must boot: the config
        defaults from the provider (the bug: scheduler:config: Field required)."""
        for name in (
            "PRIMER_SCHEDULER__PROVIDER",
            "PRIMER_SCHEDULER__CONFIG",
            "PRIMER_SCHEDULER__CONFIG__LISTEN_RECONNECT_SECONDS",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("PRIMER_SCHEDULER__PROVIDER", "postgres")
        cfg = AppConfig()
        assert cfg.scheduler is not None
        assert isinstance(cfg.scheduler.config, PostgresSchedulerConfig)
        assert cfg.scheduler.config.listen_reconnect_seconds == 2.0

    def test_env_only_provider_defaults_the_in_memory_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in (
            "PRIMER_SCHEDULER__PROVIDER",
            "PRIMER_SCHEDULER__CONFIG",
            "PRIMER_SCHEDULER__CONFIG__LISTEN_RECONNECT_SECONDS",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("PRIMER_SCHEDULER__PROVIDER", "in_memory")
        cfg = AppConfig()
        assert cfg.scheduler is not None
        assert isinstance(cfg.scheduler.config, InMemorySchedulerConfig)


class TestTomlConfigPath:
    def test_toml_db_overrides_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        sqlite_path = tmp_path / "from-toml.sqlite"
        toml_path = tmp_path / "primer.toml"
        toml_path.write_text(
            textwrap.dedent(
                f"""
                log_level = "debug"

                [db]
                provider = "sqlite"

                [db.config]
                path = "{sqlite_path}"
                """
            ),
            encoding="utf-8",
        )
        for var in ("PRIMER_DB__PROVIDER",):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("PRIMER_CONFIG_PATH", str(toml_path))
        cfg = AppConfig()
        assert cfg.log_level == "debug"
        assert cfg.db is not None
        assert cfg.db.provider == StorageProviderType.SQLITE

    def test_init_args_override_toml(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        toml_path = tmp_path / "primer.toml"
        toml_path.write_text(
            'log_level = "debug"\n', encoding="utf-8",
        )
        monkeypatch.setenv("PRIMER_CONFIG_PATH", str(toml_path))
        cfg = AppConfig(log_level="info")
        assert cfg.log_level == "info"


class TestConfigExampleYaml:
    """Guard: config.example.yaml must parse through AppConfig without error.

    This test exists to prevent config.example.yaml from drifting back to the
    old flat ``db_*`` form that AppConfig silently ignores (extra="ignore"),
    which causes a silent SQLite fallback instead of the intended Postgres
    connection.
    """

    def test_config_example_parses_without_validation_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Ensure no PRIMER_DB__* env vars bleed in from the test environment.
        for var in ("PRIMER_DB__PROVIDER", "PRIMER_DB__CONFIG__HOSTNAME"):
            monkeypatch.delenv(var, raising=False)

        assert _CONFIG_EXAMPLE.exists(), (
            f"config.example.yaml not found at {_CONFIG_EXAMPLE}"
        )
        data = yaml.safe_load(_CONFIG_EXAMPLE.read_text(encoding="utf-8"))
        assert isinstance(data, dict), "config.example.yaml must be a YAML mapping"

        # This must not raise ValidationError.
        cfg = AppConfig(**data)

        # The example file must specify a Postgres db, not fall through to
        # the embedded-SQLite default (db=None).
        assert cfg.db is not None, (
            "config.example.yaml produced db=None (SQLite fallback). "
            "The 'db:' block is missing or uses silently-ignored flat keys."
        )
        assert cfg.db.provider == StorageProviderType.POSTGRES, (
            f"Expected db.provider='postgres', got {cfg.db.provider!r}. "
            "Update config.example.yaml to use the correct nested db block."
        )


class TestWorkerPoolHeadroom:
    """AppConfig rejects a Postgres worker lane whose pool can't cover
    worker concurrency + the fixed LISTEN-connection headroom (A-I2)."""

    @staticmethod
    def _pg_config(
        *,
        concurrency: int,
        max_size: int,
        scheduler_provider: SchedulerProviderType = SchedulerProviderType.POSTGRES,
        runtime_mode: RuntimeMode = RuntimeMode.API_PLUS_WORKER,
    ) -> AppConfig:
        sched_cfg = (
            PostgresSchedulerConfig()
            if scheduler_provider == SchedulerProviderType.POSTGRES
            else InMemorySchedulerConfig()
        )
        return AppConfig(
            runtime_mode=runtime_mode,
            db=StorageProviderConfig(
                provider=StorageProviderType.POSTGRES,
                config=PostgresConfig(
                    hostname="h", username="u", password="p", database="d",
                    pool=PoolConfig(max_size=max_size),
                ),
            ),
            scheduler=SchedulerProviderConfig(
                provider=scheduler_provider, config=sched_cfg,
            ),
            worker=WorkerConfig(concurrency=concurrency),
        )

    def test_accepts_default_concurrency_and_pool(self) -> None:
        # Default 8 concurrency, default 25 pool: 8 + 8 headroom = 16 <= 25.
        cfg = self._pg_config(concurrency=8, max_size=25)
        assert cfg.worker.concurrency == 8
        assert cfg.db.config.pool.max_size == 25  # type: ignore[union-attr]

    def test_rejects_high_concurrency_over_small_pool(self) -> None:
        with pytest.raises(ConfigError) as exc:
            self._pg_config(concurrency=64, max_size=25)
        msg = str(exc.value)
        # Names both fields, the offending values, and the required minimum.
        assert "max_size" in msg
        assert "concurrency" in msg
        assert "25" in msg and "64" in msg
        assert "72" in msg  # 64 + 8 headroom

    def test_skips_when_scheduler_is_in_memory(self) -> None:
        # A Postgres db but in-memory scheduler/bus pins no per-turn LISTEN
        # connection, so the headroom guard does not apply.
        cfg = self._pg_config(
            concurrency=64, max_size=25,
            scheduler_provider=SchedulerProviderType.IN_MEMORY,
        )
        assert cfg.worker.concurrency == 64

    def test_skips_when_api_only(self) -> None:
        # No worker pool runs in api-only mode, so no pool pressure.
        cfg = self._pg_config(
            concurrency=64, max_size=25, runtime_mode=RuntimeMode.API,
        )
        assert cfg.runtime_mode == RuntimeMode.API


class TestTlsConfig:
    """The certificate, its key and the private authority are read at start; the addresses and uvicorn follow them."""

    @pytest.mark.parametrize(
        ("given", "said"),
        [
            ({"tls_cert_file": "leaf.pem"}, "without tls_key_file"),
            ({"tls_key_file": "leaf.pem"}, "without tls_cert_file"),
            ({"tls_cert_file": "ca.pem", "tls_key_file": "leaf.pem"}, "not a certificate and its private key"),
            ({"tls_ca_file": "text.pem"}, "tls_ca_file"),
            ({"tls_ca_file": "missing.pem"}, "tls_ca_file"),
            (
                {"tls_cert_file": "leaf.pem", "tls_key_file": "leaf.pem", "advertise_url": "http://primer.invalid"},
                "PRIMER_ADVERTISE_URL",
            ),
        ],
    )
    def test_files_that_do_not_do_are_refused(self, tmp_path: Path, given: dict[str, str], said: str) -> None:
        certificates(tmp_path)
        (tmp_path / "text.pem").write_text("nothing")
        with pytest.raises(ValueError, match=said):
            AppConfig(**{name: tmp_path / value if name.endswith("_file") else value for name, value in given.items()})

    def test_a_certificate_makes_everything_https(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ca_file, _ = certificates(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        leaf = tmp_path / "leaf.pem"
        cfg = AppConfig(
            host="10.1.2.3", port=9000,
            tls_cert_file="~/leaf.pem", tls_key_file="~/leaf.pem", tls_ca_file=f"~/{ca_file.name}",
        )
        assert cfg.tls_ca_file == ca_file
        assert resolved_advertise_url(cfg) == "https://10.1.2.3:9000"
        assert local_url(cfg.model_copy(update={"host": "0.0.0.0"})) == "https://127.0.0.1:9000"
        assert cfg.auth.cookie_secure is True
        assert (uvicorn_options(cfg)["ssl_certfile"], uvicorn_options(cfg)["ssl_keyfile"]) == (leaf, leaf)

    @pytest.mark.parametrize("empty", [False, True], ids=["unset", "empty"])
    def test_without_one_nothing_changes(self, monkeypatch: pytest.MonkeyPatch, empty: bool) -> None:
        for name in ("CERT", "KEY", "CA") if empty else ():
            monkeypatch.setenv(f"PRIMER_TLS_{name}_FILE", "")
        cfg = AppConfig()
        assert cfg.tls_ca_file is None
        assert (uvicorn_options(cfg)["ssl_certfile"], uvicorn_options(cfg)["ssl_keyfile"]) == (None, None)
        assert cfg.auth.cookie_secure is False
