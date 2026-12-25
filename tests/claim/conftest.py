"""Fixtures shared by the claim tests."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio

from primer.storage.postgres import PostgresStorageProvider
from tests.claim._entity_seed import EntitySeeder


@pytest_asyncio.fixture
async def seeder(pg_storage: PostgresStorageProvider) -> AsyncIterator[EntitySeeder]:
    seeder = EntitySeeder(pg_storage)
    try:
        yield seeder
    finally:
        await seeder.cleanup()
