"""Shared fixtures for the e2e suite, which runs against a live server started by ``scripts/e2e/bringup.sh``.

An unreachable server errors the modules: a broken environment must not skip silently.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import pytest_asyncio


# Without PRIMER_RUN_E2E=1 (scripts/e2e sets it) the e2e modules are ignored, so a plain ``pytest`` from the
# root does not fail collecting them.
if os.environ.get("PRIMER_RUN_E2E") != "1":
    collect_ignore_glob = ["test_*.py"]


def _base_url() -> str:
    """The server's URL: bringup.sh's default, or ``PRIMER_E2E_BASE_URL``."""
    explicit = os.environ.get("PRIMER_E2E_BASE_URL")
    if explicit:
        return explicit.rstrip("/")
    port = os.environ.get("PRIMER_E2E_PORT", "8765")
    return f"http://127.0.0.1:{port}"


@pytest.fixture(scope="session")
def base_url() -> str:
    return _base_url()


@pytest.fixture(scope="session")
def api_prefix() -> str:
    return "/v1"


@pytest_asyncio.fixture
async def anon_client(base_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """A client with NO login, for the 401 path and the auth flow."""
    async with httpx.AsyncClient(
        base_url=base_url, timeout=httpx.Timeout(30.0, connect=10.0),
    ) as c:
        yield c


@pytest_asyncio.fixture
async def client(base_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """A client registered and logged in as the operator, per test so a logout cannot leak into another."""
    import contextlib

    async with httpx.AsyncClient(
        base_url=base_url, timeout=httpx.Timeout(30.0, connect=10.0),
    ) as c:
        with contextlib.suppress(Exception):
            await c.post("/v1/auth/register", json=_E2E_USER)
            await c.post("/v1/auth/login", json=_E2E_USER)
        yield c


@pytest.fixture(scope="session")
def shared_client(base_url: str) -> Iterator[httpx.Client]:
    """A signed-in sync client for shared set-up: an async client belongs to one test's loop."""
    with httpx.Client(base_url=base_url, timeout=httpx.Timeout(30.0, connect=10.0)) as c:
        c.post("/v1/auth/register", json=_E2E_USER)
        c.post("/v1/auth/login", json=_E2E_USER).raise_for_status()
        yield c


@pytest.fixture
def unique_suffix() -> str:
    """A short random suffix so entity names cannot collide."""
    return uuid.uuid4().hex[:12]


from tests._support.testconfig import Caps, load_config  # noqa: E402
from tests._support.mock_llm_fixtures import mock_llm  # noqa: E402,F401
from tests._support.mcp_fixtures import (  # noqa: E402,F401
    mcp_http_url,
    mcp_stdio_command,
)
from tests._support.seeding import (  # noqa: E402,F401
    local_workspace,
    scripted_provider,
)


@pytest.fixture(scope="session")
def testcfg() -> dict:
    return load_config()


@pytest.fixture(scope="session")
def caps(testcfg: dict) -> Caps:
    return Caps(testcfg)


# Register (later registers 4xx, ignored) and log in. Opt-in through ``authed_client``, not autouse.
_E2E_USER = {"username": "e2e", "password": "e2e-password-123"}


@pytest_asyncio.fixture
async def authed_client(client):
    # ``client`` is authenticated; ``authed_client`` is kept for the modules that name it.
    return client


# The shared pgvector SemanticSearchProvider body. Use it, not a literal: a hardcoded localhost:5432 can be some other
# postgres on a dev host. PRIMER_DB_PORT, PRIMER_DB_USER and PRIMER_DB_PASSWORD are the ones bringup.sh reads; host and
# database are fixed because bringup.sh always creates "primer_e2e" on localhost.


def pgvector_ssp_config(
    *,
    hostname: str | None = None,
    port: int | None = None,
    database: str | None = None,
    username: str | None = None,
    password: str | None = None,
    db_schema: str = "public",
) -> dict:
    """The pgvector ``config`` object alone."""
    return {
        "hostname": hostname or "localhost",
        "port": port if port is not None
        else int(os.environ.get("PRIMER_DB_PORT", "5432")),
        "database": database or "primer_e2e",
        "username": username or os.environ.get("PRIMER_DB_USER", "primer"),
        "password": password or os.environ.get("PRIMER_DB_PASSWORD", "primer"),
        "db_schema": db_schema,
    }


def pgvector_ssp_body(entity_id: str, **config_overrides) -> dict:
    """A ``POST /v1/ssp`` body for the postgres bringup.sh created for this run."""
    return {
        "id": entity_id,
        "provider": "pgvector",
        "config": pgvector_ssp_config(**config_overrides),
    }
