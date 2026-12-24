"""The shared e2e server keeps tool jobs switched off, so these journeys start a cluster of their own."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import pytest_asyncio

from tests.distributed.cluster import TestCluster
from tests.e2e.tool_jobs.harness import new_cluster, new_schema

if os.environ.get("PRIMER_RUN_E2E") != "1":
    collect_ignore_glob = ["test_*.py"]


@pytest.fixture(scope="module")
def cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestCluster]:
    """One API and two workers with the switch on, shared by the journeys that do not break it."""
    deployment = new_cluster(tmp_path_factory.mktemp("home"), schema=new_schema(), start_port=8310)
    try:
        asyncio.run(deployment.start())
        asyncio.run(deployment.authenticate())
        yield deployment
    finally:
        asyncio.run(deployment.stop())


@pytest_asyncio.fixture
async def api(cluster: TestCluster) -> AsyncIterator[httpx.AsyncClient]:
    async with cluster.client(0) as client:
        client.timeout = httpx.Timeout(30.0)
        yield client
