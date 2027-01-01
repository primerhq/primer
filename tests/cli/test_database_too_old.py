"""``primer init``, ``primer api`` and ``primer worker`` refuse a database from before 1.0 with a message, not a traceback."""

from __future__ import annotations

import asyncio
import re
import socket
import sqlite3
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

import primer.cli as cli_mod
from primer.model.provider import SqliteConfig
from primer.model.user import User
from primer.storage.sqlite import SqliteStorageProvider

# Rich draws an error panel around a refusal and colours it on CI runners.
_DECORATION = re.compile(r"\x1b\[[0-9;]*m|[│╭╮╰╯─]")


def _flat(output: str) -> str:
    return " ".join(_DECORATION.sub(" ", output).split())


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _seed_an_old_database(path: Path) -> None:
    """A database an older primer used: a user, and a schema version below 1.0's."""
    sp = SqliteStorageProvider(SqliteConfig(path=str(path)))
    await sp.initialize()
    try:
        await sp.set_schema_version(20, migrated_at=datetime(2026, 1, 1, tzinfo=UTC))
        await sp.get_storage(User).create(
            User(id="u1", username="ada", created_at=datetime(2026, 1, 1, tzinfo=UTC), role="admin")
        )
    finally:
        await sp.aclose()


def _dump(path: Path) -> list[str]:
    with sqlite3.connect(path) as conn:
        return list(conn.iterdump())


@pytest.mark.parametrize("command", ["init", "api", "worker"])
def test_a_database_older_than_1_0_ends_the_command_with_the_message(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "old.sqlite"
    asyncio.run(_seed_an_old_database(database))
    before = _dump(database)
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent(
            f"""\
            db:
              provider: sqlite
              config:
                path: {database}
            host: 127.0.0.1
            port: {_free_port()}
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli_mod, "_apply_logging", lambda _config: None)
    monkeypatch.setattr(cli_mod, "_run_uvicorn", lambda _config: pytest.fail("the server started on a refused database"))

    result = CliRunner().invoke(cli_mod.app, [command, "--config", str(config)])

    assert result.exit_code != 0, result.output
    assert "Traceback" not in result.output, result.output
    output = _flat(result.output)
    assert "older than primer 1.0 (schema version 20)" in output, output
    assert "Start it once with primer 1.0.3" in output, output
    assert _dump(database) == before
    assert not (tmp_path / "encryption.key").exists()


@pytest.mark.parametrize("command", ["api", "worker"])
def test_a_database_that_cannot_be_read_is_left_to_the_server_start(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(f"host: 127.0.0.1\nport: {_free_port()}\n", encoding="utf-8")
    started: list[object] = []

    def _cannot_build(_config: object) -> object:
        raise RuntimeError("password authentication failed")

    monkeypatch.setattr(cli_mod, "_apply_logging", lambda _config: None)
    monkeypatch.setattr(cli_mod, "_build_storage_provider", _cannot_build)
    monkeypatch.setattr(cli_mod, "_run_uvicorn", started.append)

    result = CliRunner().invoke(cli_mod.app, [command, "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert len(started) == 1
