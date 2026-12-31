"""The protection route's TLS answer against a real server: the transport it reads is private to asyncpg."""

from __future__ import annotations

from primer.api.routers.setup import _postgres_link
from primer.storage.postgres import PostgresStorageProvider
from tests._support.pg_config import parse_postgres_url
from tests.pg_gate import postgres_marks, require_postgres_url

pytestmark = postgres_marks("the link status test")


async def test_a_server_without_tls_is_not_encrypted_rather_than_not_known():
    provider = PostgresStorageProvider(parse_postgres_url(require_postgres_url("the link status test")))
    await provider.initialize()
    try:
        link = await _postgres_link("database", provider.pool)
    finally:
        await provider.aclose()

    assert link.encrypted is False
