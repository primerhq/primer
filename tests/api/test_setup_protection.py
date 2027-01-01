"""``GET /v1/setup/protection``: which connections and stored secrets are encrypted."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from primer.api.routers import setup as setup_router_module
from primer.model.providers.storage import PostgresConfig
from primer.model.providers.vector import PgVectorConfig
from primer.model.workspace import (
    ContainerConnectionRemote,
    ContainerConnectionSocket,
    ContainerReachabilityHostPort,
    ContainerWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
)
from primer.secret.at_rest import EncryptionStatus
from primer.storage.postgres import PostgresStorageProvider
from primer.vector.pgvector import PgVectorStoreProvider


class _Pool:
    """What the route uses of an asyncpg pool: ``acquire`` and the connection's transport."""

    def __init__(self, encrypted: bool = False, *, conn: object = None) -> None:
        self._conn = conn if conn is not None else _connection(encrypted)

    @asynccontextmanager
    async def acquire(self, *, timeout: float | None = None):
        if self._conn is _NEVER_ANSWERS:
            await asyncio.sleep(60)
        yield self._conn


_NEVER_ANSWERS = object()


def _connection(encrypted: bool):
    info = {"ssl_object": object() if encrypted else None}
    return SimpleNamespace(_transport=SimpleNamespace(get_extra_info=info.get))


class _MainDatabase(PostgresStorageProvider):
    """A Postgres storage provider for the ``isinstance`` check; the rows stay in the fake storage."""

    def __init__(self, rows, pool: _Pool) -> None:
        super().__init__(PostgresConfig(hostname="db", username="u", password="p", database="d"))
        self._rows = rows
        self._pool = pool

    def get_storage(self, model_class):
        return self._rows.get_storage(model_class)


def _vector_store(encrypted: bool, *, tls: str | None = None) -> PgVectorStoreProvider:
    store = PgVectorStoreProvider(PgVectorConfig(hostname="db", username="u", password="p", database="d", tls=tls))
    store._pool = _Pool(encrypted)
    return store


async def _docker_provider(app, row_id: str, connection) -> None:
    await app.state.storage_provider.get_storage(WorkspaceProvider).create(
        WorkspaceProvider(
            id=row_id,
            provider=WorkspaceProviderType.CONTAINER,
            config=ContainerWorkspaceConfig(
                runtime="docker", connection=connection, reachability=ContainerReachabilityHostPort()
            ),
        )
    )


async def _links(client) -> dict[str, dict]:
    response = await client.get("/v1/setup/protection")
    assert response.status_code == 200, response.text
    return {link["name"]: link for link in response.json()["links"]}


async def test_an_install_with_no_link_lists_none(client):
    assert await _links(client) == {}


async def test_the_stored_secrets_are_told_as_the_start_found_them(client, app):
    found = {"encrypted": True, "source": "made", "path": "/data/encryption.key", "old_key_can_go": False}
    app.state.stored_secrets = EncryptionStatus(**found)

    assert (await client.get("/v1/setup/protection")).json()["stored_secrets"] == found


async def test_each_remote_docker_is_listed_from_its_url(client, app):
    await _docker_provider(app, "plain", ContainerConnectionRemote(url="tcp://docker:2375"))
    await _docker_provider(app, "secure", ContainerConnectionRemote(url="https://docker:2376"))
    await _docker_provider(app, "certs", ContainerConnectionRemote(url="tcp://docker:2376", tls_ca="ca"))
    await _docker_provider(app, "local", ContainerConnectionSocket(socket_path="/var/run/docker.sock"))

    assert await _links(client) == {
        "plain": {"name": "plain", "kind": "docker", "encrypted": False, "verified": False},
        "secure": {"name": "secure", "kind": "docker", "encrypted": True, "verified": True},
        "certs": {"name": "certs", "kind": "docker", "encrypted": True, "verified": True},
    }


async def test_postgres_links_say_how_primer_is_connected(client, app, monkeypatch):
    monkeypatch.delenv("PGSSLMODE", raising=False)
    app.state.storage_provider = _MainDatabase(app.state.storage_provider, _Pool(True))
    app.state.semantic_search_registry._instances["vectors"] = _vector_store(False)

    assert await _links(client) == {
        "database": {"name": "database", "kind": "postgres", "encrypted": True, "verified": False},
        "vectors": {"name": "vectors", "kind": "postgres", "encrypted": False, "verified": False},
    }


async def test_verified_comes_from_the_setting_and_else_from_pgsslmode(client, app, monkeypatch):
    monkeypatch.setenv("PGSSLMODE", "verify-full")
    app.state.storage_provider = _MainDatabase(app.state.storage_provider, _Pool(True))
    app.state.semantic_search_registry._instances["vectors"] = _vector_store(True, tls="require")

    links = await _links(client)

    assert links["database"]["verified"] is True
    assert links["vectors"]["verified"] is False


@pytest.mark.parametrize("conn", [_NEVER_ANSWERS, SimpleNamespace()], ids=["no answer", "no transport to read"])
async def test_a_link_that_cannot_be_read_is_not_known(client, app, monkeypatch, conn):
    monkeypatch.setattr(setup_router_module, "_LINK_CHECK_SECONDS", 0.05)
    app.state.storage_provider = _MainDatabase(app.state.storage_provider, _Pool(conn=conn))

    assert (await _links(client))["database"]["encrypted"] is None


async def test_the_link_between_processes_is_listed_once_another_machine_used_it(client, app):
    for encrypted in (True, False):
        app.state.machine_hub.peers_encrypted = encrypted
        assert await _links(client) == {
            "between primer processes": {
                "name": "between primer processes", "kind": "process", "encrypted": encrypted, "verified": encrypted,
            }
        }
