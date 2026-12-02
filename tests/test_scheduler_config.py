"""Tests for primer.model.scheduler config models."""

from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from primer.model.scheduler import (
    InMemorySchedulerConfig,
    PostgresSchedulerConfig,
    RuntimeMode,
    SchedulerProviderConfig,
    SchedulerProviderType,
    WorkerConfig,
)


def test_runtime_mode_values():
    assert RuntimeMode.API.value == "api"
    assert RuntimeMode.WORKER.value == "worker"
    assert RuntimeMode.API_PLUS_WORKER.value == "api+worker"


def test_worker_config_defaults():
    cfg = WorkerConfig()
    assert cfg.concurrency == 8
    assert cfg.heartbeat_interval_seconds == 10
    assert cfg.lease_ttl_seconds == 30
    assert cfg.max_attempts == 5


def test_worker_config_lease_ttl_must_exceed_2x_heartbeat():
    """The validator must reject configs that would let leases expire
    between heartbeats."""
    with pytest.raises(ValidationError):
        WorkerConfig(heartbeat_interval_seconds=20, lease_ttl_seconds=30)


def test_worker_config_lease_ttl_at_exactly_2x_is_accepted():
    cfg = WorkerConfig(heartbeat_interval_seconds=10, lease_ttl_seconds=20)
    assert cfg.lease_ttl_seconds == 20


def test_scheduler_config_postgres_round_trip():
    cfg = SchedulerProviderConfig(
        provider=SchedulerProviderType.POSTGRES,
        config=PostgresSchedulerConfig(),
    )
    again = SchedulerProviderConfig.model_validate(cfg.model_dump(mode="json"))
    assert again.provider == SchedulerProviderType.POSTGRES
    assert isinstance(again.config, PostgresSchedulerConfig)


def test_scheduler_config_in_memory_round_trip():
    cfg = SchedulerProviderConfig(
        provider=SchedulerProviderType.IN_MEMORY,
        config=InMemorySchedulerConfig(),
    )
    again = SchedulerProviderConfig.model_validate(cfg.model_dump(mode="json"))
    assert again.provider == SchedulerProviderType.IN_MEMORY


def test_postgres_scheduler_config_default_listen_reconnect():
    cfg = PostgresSchedulerConfig()
    assert cfg.listen_reconnect_seconds == 2.0


def test_scheduler_config_defaults_the_config_from_the_provider():
    """Naming the provider is enough: a missing config becomes the provider's own default."""
    cfg = SchedulerProviderConfig(provider=SchedulerProviderType.POSTGRES)
    assert isinstance(cfg.config, PostgresSchedulerConfig)
    assert cfg.config.listen_reconnect_seconds == 2.0
    cfg = SchedulerProviderConfig(provider=SchedulerProviderType.IN_MEMORY)
    assert isinstance(cfg.config, InMemorySchedulerConfig)


def test_scheduler_config_null_config_follows_the_provider():
    cfg = SchedulerProviderConfig.model_validate(
        {"provider": "postgres", "config": None}
    )
    assert isinstance(cfg.config, PostgresSchedulerConfig)
    cfg = SchedulerProviderConfig.model_validate(
        {"provider": "in_memory", "config": None}
    )
    assert isinstance(cfg.config, InMemorySchedulerConfig)


def test_scheduler_config_empty_dict_follows_the_provider():
    """docker's entrypoint renders config: {} for both providers; the type must follow
    the provider, not the union's order."""
    pg = SchedulerProviderConfig.model_validate({"provider": "postgres", "config": {}})
    assert isinstance(pg.config, PostgresSchedulerConfig)
    im = SchedulerProviderConfig.model_validate({"provider": "in_memory", "config": {}})
    assert isinstance(im.config, InMemorySchedulerConfig)


def test_postgres_config_dict_is_validated_as_the_postgres_config():
    cfg = SchedulerProviderConfig.model_validate(
        {"provider": "postgres", "config": {"listen_reconnect_seconds": 5}}
    )
    assert isinstance(cfg.config, PostgresSchedulerConfig)
    assert cfg.config.listen_reconnect_seconds == 5


def test_postgres_config_out_of_range_value_is_rejected():
    with pytest.raises(ValidationError):
        SchedulerProviderConfig.model_validate(
            {"provider": "postgres", "config": {"listen_reconnect_seconds": 999}}
        )


def test_unknown_config_keys_are_dropped_with_a_warning(caplog):
    """An upgrade must not break a config that worked: stray keys (like the dsn
    tests/workspace/test_local_workspace_policy.py passes) are dropped with a
    warning naming the provider and the keys, not an error."""
    with caplog.at_level(logging.WARNING, logger="primer.model.scheduler"):
        cfg = SchedulerProviderConfig.model_validate(
            {"provider": "postgres", "config": {"dsn": "postgresql://x/y"}}
        )
    assert isinstance(cfg.config, PostgresSchedulerConfig)
    assert cfg.config.listen_reconnect_seconds == 2.0  # dsn dropped, default kept
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "postgres" in r.message and "dsn" in r.message for r in warnings
    ), [r.message for r in caplog.records]


def test_in_memory_config_carrying_a_postgres_field_is_dropped_with_a_warning(caplog):
    """The in_memory scheduler has no knobs: a postgres key under it is dropped with
    a warning, not a silently-wrong PostgresSchedulerConfig and not an error."""
    with caplog.at_level(logging.WARNING, logger="primer.model.scheduler"):
        cfg = SchedulerProviderConfig.model_validate(
            {"provider": "in_memory", "config": {"listen_reconnect_seconds": 5}}
        )
    assert isinstance(cfg.config, InMemorySchedulerConfig)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "in_memory" in r.message and "listen_reconnect_seconds" in r.message
        for r in warnings
    ), [r.message for r in caplog.records]
