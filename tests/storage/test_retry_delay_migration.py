"""Migration 52: the stored providers move to a retry delay and a backoff, and nothing else in their rows changes."""

from __future__ import annotations

import pytest

from primer.model.provider import LLMProvider, SqliteConfig
from primer.storage.migrations.m052_retry_delay import PROVIDERS, M052RetryDelay
from primer.storage.sqlite import SqliteStorageProvider

_KEPT = {"max_concurrency": 4, "max_retries": 2, "request_timeout_seconds": 300.0, "connect_timeout_seconds": None}


@pytest.fixture
async def sp(tmp_path):
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "limits.sqlite"))
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


@pytest.mark.parametrize("model", PROVIDERS, ids=lambda m: m.__name__)
@pytest.mark.parametrize(
    ("stored", "delay", "backoff"),
    [
        ({"retry_backoff_seconds": 1.0, "retry_backoff_max_seconds": 16.0}, 5.0, 300.0),
        ({}, 5.0, 300.0),
        ({"retry_backoff_seconds": 7.5, "retry_backoff_max_seconds": 60.0}, 7.5, 300.0),
        ({"retry_backoff_seconds": 0.0}, 0.0, 300.0),
        ({"retry_delay_seconds": 9.0, "retry_backoff_seconds": 45.0}, 9.0, 45.0),
    ],
    ids=["old-defaults", "never-set", "customised", "no-wait", "already-moved"],
)
async def test_52_moves_the_retry_settings_and_nothing_else(sp, model, stored, delay, backoff):
    rows = sp.get_storage(model)
    config = {"api_key": "sk-kept", "url": "http://provider.test"}
    await rows.create(model(id="p-1", limits={**_KEPT, **stored}, config=config))

    for _ in range(2):                                  # a second run changes nothing
        await M052RetryDelay().apply(sp)
        row = await rows.get("p-1")
        assert row.limits == {**_KEPT, "retry_delay_seconds": delay, "retry_backoff_seconds": backoff}
        assert row.model_extra["config"] == config


async def test_52_leaves_a_row_without_limits_and_an_empty_store(sp):
    await M052RetryDelay().apply(sp)
    rows = sp.get_storage(PROVIDERS[0])
    await rows.create(PROVIDERS[0](id="p-1"))
    await M052RetryDelay().apply(sp)
    assert (await rows.get("p-1")).limits is None


async def test_52_writes_the_table_the_providers_are_read_from(sp):
    await sp.get_storage(PROVIDERS[0]).create(PROVIDERS[0](
        id="p-1", provider="ollama", config={"url": "http://provider.test"},
        limits={"max_concurrency": 1, "retry_backoff_seconds": 1.0, "retry_backoff_max_seconds": 16.0},
    ))
    await M052RetryDelay().apply(sp)
    limits = (await sp.get_storage(LLMProvider).get("p-1")).limits
    assert (limits.retry_delay_seconds, limits.retry_backoff_seconds) == (5.0, 300.0)
