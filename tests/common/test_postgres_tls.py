"""How the ``tls`` and ``tls_ca`` settings of a Postgres config reach asyncpg."""

from __future__ import annotations

import ssl

import asyncpg
import pytest
from pydantic import ValidationError

from primer.common.postgres_tls import connect_arguments
from primer.model.except_ import ConfigError, ProviderError
from primer.model.provider import PgVectorConfig, PostgresConfig
from primer.storage.postgres import PostgresStorageProvider
from primer.vector.pgvector import PgVectorStoreProvider, catalogue_has_collections, probe_postgres_reachable
from tests.runner._primer import certificates

_CONN = dict(hostname="db.invalid", port=5432, username="u", password="p", database="d")


def _config(**tls) -> PostgresConfig:
    return PostgresConfig(**_CONN, **tls)


@pytest.mark.parametrize("settings", [{}, {"tls_ca": ""}], ids=["nothing set", "an empty CA"])
def test_an_unset_tls_leaves_ssl_to_the_driver(settings):
    assert connect_arguments(_config(**settings)) == {
        "host": "db.invalid", "port": 5432, "user": "u", "password": "p", "database": "d",
    }


@pytest.mark.parametrize("word", ["disable", "prefer", "require"])
def test_a_mode_is_passed_on_as_the_word(word):
    assert connect_arguments(_config(tls=word))["ssl"] == word


def test_verify_full_checks_the_certificate_and_the_host_name():
    context = connect_arguments(_config(tls="verify-full"))["ssl"]

    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize("shape", ["path", "text", "line breaks dropped", "line breaks made spaces"])
def test_verify_full_trusts_the_given_ca_and_no_other(tmp_path, shape):
    ca_file, _ = certificates(tmp_path)
    pem = ca_file.read_text()
    ca = {
        "path": str(ca_file),
        "text": pem,
        "line breaks dropped": pem.replace("\n", ""),
        "line breaks made spaces": pem.replace("\n", " "),
    }[shape]

    context = connect_arguments(_config(tls="verify-full", tls_ca=ca))["ssl"]

    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert [cert["subject"] for cert in context.get_ca_certs()] == [((("commonName", "test ca"),),)]


@pytest.mark.parametrize(
    "ca",
    [
        "/nonexistent/ca.pem",
        "-----BEGIN CERTIFICATE-----\nbm90IGEgY2VydGlmaWNhdGU=\n-----END CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n\u201cbm90\u201d\n-----END CERTIFICATE-----\n",
    ],
    ids=["no such file", "not a certificate", "not ascii"],
)
def test_a_ca_that_cannot_be_read_names_the_host_and_not_the_text(ca):
    with pytest.raises(ConfigError) as refused:
        connect_arguments(_config(tls="verify-full", tls_ca=ca))

    assert "db.invalid" in str(refused.value) and "bm90" not in str(refused.value)


@pytest.mark.parametrize("tls", [None, "disable", "prefer", "require"])
def test_a_ca_is_refused_unless_tls_is_verify_full(tls):
    with pytest.raises(ValidationError, match="tls_ca is used with tls 'verify-full'"):
        _config(tls=tls, tls_ca="/etc/postgres/ca.pem")


class _Stop(Exception):
    pass


@pytest.fixture
def opened(monkeypatch) -> list[dict]:
    """What each connect call was given; none of them opens anything."""
    calls: list[dict] = []

    async def record(*args, **kwargs):
        calls.append(kwargs)
        raise _Stop

    monkeypatch.setattr(asyncpg, "connect", record)
    monkeypatch.setattr(asyncpg, "create_pool", record)
    return calls


async def test_every_place_that_connects_takes_the_setting(opened):
    vector = PgVectorConfig(**_CONN, tls="require")
    for initialize in (
        PostgresStorageProvider(_config(tls="require")).initialize,
        PgVectorStoreProvider(vector).initialize,
    ):
        with pytest.raises(ProviderError):
            await initialize()
    for probe in (probe_postgres_reachable, catalogue_has_collections):
        with pytest.raises(_Stop):
            await probe(vector)

    assert [call["ssl"] for call in opened] == ["require"] * 4


async def test_an_unreadable_ca_stays_a_config_error_and_nothing_is_opened(opened):
    provider = PostgresStorageProvider(_config(tls="verify-full", tls_ca="/nonexistent/ca.pem"))

    with pytest.raises(ConfigError):
        await provider.initialize()

    assert opened == []
