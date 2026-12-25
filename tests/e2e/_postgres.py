"""A connection to the database that the end-to-end bringup provisions."""

from __future__ import annotations

import os

import asyncpg


def pg_port() -> int:
    """Host port of the e2e Postgres.

    docker-compose.yml publishes it on ``PRIMER_DB_PORT`` (default 5432);
    these tests reach past the API to the same database, so they have to
    agree with it or they fail on any machine where 5432 is taken.
    """
    return int(os.environ.get("PRIMER_DB_PORT", "5432"))


async def pg_connect() -> asyncpg.Connection:
    return await asyncpg.connect(
        host="localhost",
        port=pg_port(),
        user="primer",
        password="primer",
        database="primer_e2e",
    )
