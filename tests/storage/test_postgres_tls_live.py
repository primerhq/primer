"""The ``tls`` setting and the protection route's answer against a real server, which offers no TLS."""

from __future__ import annotations

import pytest

from primer.api.routers.setup import _postgres_link
from primer.model.except_ import ProviderError
from primer.model.providers.storage import PostgresConfig
from primer.storage.postgres import PostgresStorageProvider
from tests._support.pg_config import parse_postgres_url
from tests.pg_gate import postgres_marks, require_postgres_url

pytestmark = postgres_marks("the Postgres TLS tests")


def _config() -> PostgresConfig:
    return parse_postgres_url(require_postgres_url("the Postgres TLS tests"))


async def test_a_server_without_tls_is_not_encrypted_rather_than_not_known():
    """The transport the answer is read from is private to asyncpg: a move shows here."""
    provider = PostgresStorageProvider(_config())
    await provider.initialize()
    try:
        link = await _postgres_link("database", provider.pool)
    finally:
        await provider.aclose()

    assert link.encrypted is False


async def test_require_against_a_server_without_tls_opens_no_connection():
    with pytest.raises(ProviderError):
        await PostgresStorageProvider(_config().model_copy(update={"tls": "require"})).initialize()
