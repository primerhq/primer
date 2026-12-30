"""Pages on Postgres, where two changes really run at the same time."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from primer.artifacts.service import Artifacts, SlugTaken
from primer.storage.postgres import PostgresStorageProvider
from tests.artifacts.conftest import ANN, add_workspace, held, make, page_files
from tests.pg_gate import postgres_marks
from tests.storage.test_storage_contract import _pg_config_for_test

pytestmark = [*postgres_marks("the Postgres page tests"), pytest.mark.asyncio]


@pytest_asyncio.fixture
async def sp() -> AsyncIterator[PostgresStorageProvider]:
    provider = PostgresStorageProvider(_pg_config_for_test().config)
    await provider.initialize()
    try:
        await add_workspace(provider)
        yield provider
    finally:
        async with provider.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{provider.schema}" CASCADE')
        await provider.aclose()


async def test_publishes_at_once_are_numbered_one_after_the_other(sp) -> None:
    pages = Artifacts(sp)
    page = await make(pages, sp)

    versions = await asyncio.gather(*(pages.publish(ANN, page.id) for _ in range(8)))

    assert sorted(version.number for version in versions) == list(range(1, 9))
    page = await pages.get(ANN, page.id)
    assert (page.live, page.last_version, page.kept) == (8, 8, list(range(1, 9)))


async def test_a_taken_address_is_refused_and_nothing_is_held_for_it(sp) -> None:
    pages = Artifacts(sp)
    await make(pages, sp, slug="sales")
    other = await make(pages, sp, slug="other", files=await page_files(sp, index="o-2"))

    with pytest.raises(SlugTaken):
        await make(pages, sp, slug="sales", files=await page_files(sp, index="o-3"))
    with pytest.raises(SlugTaken):
        await pages.change(ANN, other.id, slug="sales")

    assert set(await held(sp)) == {"o-1", "o-2"}
    assert (await pages.get(ANN, other.id)).slug == "other"
