"""``primer encryption``: what each command changes, what it leaves alone, and that it prints no key."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from primer import cli_encryption
from primer.api.config import AppConfig
from primer.cli import app
from primer.common.secret_box import SecretBox
from primer.model.except_ import ConfigError
from primer.model.mcp_oauth import McpOAuthClient, McpOAuthPendingSignIn, McpOAuthTokenSet
from primer.model.providers.llm import LLMProvider
from primer.model.secret import Secret
from primer.model.trigger import Trigger
from primer.secret.at_rest import open_storage, stored_secret_models
from primer.storage.sealing import KeyState, Sealer, SecretKey, key_ids_in
from primer.storage.sqlite import SqliteStorageProvider
from tests.secret.test_at_rest import (
    KEY,
    KEY2,
    KEY3,
    SESSION,
    _assert_opens,
    _config,
    _isolated,  # noqa: F401 (autouse: a clean environment, and no key in any log)
    _provider,
    _raw,
    _seed,
    _start,
    _state,
)
from tests.storage.test_sealed_rows import SAMPLES, SECRET

#: What ``forget`` removes; every other model is emptied.
REMOVED = {Secret, McpOAuthClient, McpOAuthPendingSignIn, McpOAuthTokenSet}


def _run(tmp_path: Path, *args: str, answer: str | None = None):
    config = tmp_path / "config.yaml"
    database = {"provider": "sqlite", "config": {"path": str(tmp_path / "p.sqlite")}}
    config.write_text(yaml.safe_dump({"db": database}))
    result = CliRunner().invoke(app, ["encryption", *args, "--config", str(config)], input=answer)
    for text in (KEY, KEY2, KEY3, SECRET):
        assert text not in result.output
    return result


def _id(key: str) -> str:
    return SecretKey.from_text(key).id


def _row(model, row_id: str):
    return model.model_validate({"id": row_id, **SAMPLES[model]})


async def _encrypted(config: AppConfig) -> None:
    """A database an install without a key filled, encrypted by a start with the key of ``config``."""
    await _seed(config)
    await _start(config)


async def _snapshot(config: AppConfig) -> tuple:
    async with _provider(config) as sp:
        session = await sp.raw_session_secret()
    return await _raw(config, LLMProvider, "llm"), await _raw(config, Secret, "s"), session, await _state(config)


def test_on_makes_the_sqlite_key_once_and_writes_no_row(tmp_path) -> None:
    asyncio.run(_seed(_config(tmp_path)))
    before = asyncio.run(_snapshot(_config(tmp_path)))

    first = _run(tmp_path, "on")
    path = tmp_path / "encryption.key"
    text = path.read_text().strip()
    again = _run(tmp_path, "on")

    assert (first.exit_code, again.exit_code) == (0, 0), first.output + again.output
    assert "not encrypted; no key was found" in first.output and "Restart primer" in first.output
    assert _id(text) in again.output and path.read_text().strip() == text
    assert path.stat().st_mode & 0o777 == 0o600 and text not in first.output + again.output
    assert asyncio.run(_snapshot(_config(tmp_path))) == before


def test_on_print_puts_a_key_on_standard_output_and_writes_none(tmp_path, monkeypatch) -> None:
    printed = _run(tmp_path, "on", "--print")
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", KEY)
    refused = _run(tmp_path, "on", "--print")
    given = _run(tmp_path, "on")

    assert printed.exit_code == 0 and re.fullmatch(r"[0-9a-f]{64}\n", printed.stdout)
    assert "Restart primer" in printed.stderr and not (tmp_path / "encryption.key").exists()
    assert refused.exit_code == 1 and refused.stdout == ""
    assert given.exit_code == 0 and "Restart primer" in given.output


def test_a_command_waits_for_a_primer_that_is_starting(tmp_path, monkeypatch) -> None:
    def taken(self):
        raise ConfigError("the lock of a start")

    monkeypatch.setattr(SqliteStorageProvider, "migration_lock", taken)

    result = _run(tmp_path, "on")

    assert result.exit_code == 1 and "the lock of a start" in result.output
    assert not (tmp_path / "encryption.key").exists()


def test_on_makes_no_key_for_a_database_that_needs_another(tmp_path) -> None:
    asyncio.run(_encrypted(_config(tmp_path, encryption_key=KEY)))

    result = _run(tmp_path, "on")

    assert result.exit_code == 1 and "primer encryption forget" in result.output
    assert not (tmp_path / "encryption.key").exists()


@pytest.mark.parametrize(
    ("start", "variable", "said"),
    [(False, "KEY", "not encrypted"), (True, "KEY", "open everything"), (True, "KEY_OLD", "open everything")],
)
def test_forget_refuses_when_there_is_nothing_to_forget(tmp_path, monkeypatch, start, variable, said) -> None:
    asyncio.run((_encrypted if start else _seed)(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv(f"PRIMER_ENCRYPTION_{variable}", KEY)

    result = _run(tmp_path, "forget", "--yes")

    assert result.exit_code == 1 and said in result.output


def test_forget_takes_a_new_key_when_nothing_is_stored_under_the_lost_one(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PRIMER_AUTH__SESSION_SECRET", SESSION)  # so that none is stored
    asyncio.run(_start(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", KEY2)

    result = _run(tmp_path, "forget", "--yes")

    assert result.exit_code == 0, result.output
    assert asyncio.run(_start(_config(tmp_path, encryption_key=KEY2))).status.encrypted


@pytest.mark.parametrize(
    ("terminal", "answer", "said"),
    [(True, "n\n", "nothing was changed"), (False, "y\n", "no terminal")],
    ids=["no", "nobody to ask"],
)
@pytest.mark.parametrize(("command", "key"), [("forget", KEY2), ("off", KEY)])
def test_nothing_changes_without_a_yes(tmp_path, monkeypatch, command, key, terminal, answer, said) -> None:
    asyncio.run(_encrypted(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", key)
    monkeypatch.setattr(cli_encryption, "_is_terminal", lambda: terminal)
    before = asyncio.run(_snapshot(_config(tmp_path)))

    result = _run(tmp_path, command, answer=answer)

    assert result.exit_code == 1 and said in result.output
    assert "Stop every primer process first" in result.output  # said before it asks
    assert asyncio.run(_snapshot(_config(tmp_path))) == before


async def _seed_every_model(config: AppConfig) -> None:
    async with _provider(config) as sp:
        await open_storage(config, sp)
        for model in stored_secret_models():
            await sp.get_storage(model).create(_row(model, model.__name__.lower()))


async def _assert_every_row_reads(config: AppConfig) -> None:
    async with _provider(config) as sp:
        await open_storage(config, sp)  # the start accepts the new key
        assert (await sp.get_system_state()).session_secret
        for model in stored_secret_models():
            row = await sp.get_storage(model).get(model.__name__.lower())
            assert (row is None) == (model in REMOVED), model.__name__
        hook = await sp.get_storage(Trigger).get("trigger")
        left = hook.config.hmac_secret.get_secret_value()  # every request is refused while that secret is not there
        assert re.fullmatch(r"\$\{secret:ENTER_AGAIN_[0-9a-f]{16}\}", left)


def test_forget_leaves_every_secret_model_readable(tmp_path, monkeypatch) -> None:
    asyncio.run(_encrypted(_config(tmp_path, encryption_key=KEY)))
    asyncio.run(_seed_every_model(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", KEY2)

    result = _run(tmp_path, "forget", "--yes")

    assert result.exit_code == 0, result.output
    assert "LLMProvider 'llm': " in result.output and "Secret 's': removed" in result.output
    assert "the session secret" in result.output
    asyncio.run(_assert_every_row_reads(_config(tmp_path, encryption_key=KEY2)))


def _sealed_by(name: str, material: str) -> Secret:
    """A named secret whose value primer itself sealed with ``material``."""
    return Secret(id=name, name=name, description="d", value=SecretBox.from_key_material(material).encrypt("tok"))


async def _seed_half_changed(config: AppConfig) -> None:
    """A change from KEY to KEY2 that stopped halfway, and two rows with a secret under a key nobody has."""
    async with _provider(config) as sp:
        await open_storage(config, sp)
        await sp.get_storage(LLMProvider).create(_row(LLMProvider, "old"))
        for name, material in (("by_old_key", KEY), ("by_session", SESSION), ("by_nobody", KEY3)):
            await sp.get_storage(Secret).create(_sealed_by(name, material))
        sp.sealer = Sealer(SecretKey.from_text(KEY2))
        await sp.get_storage(LLMProvider).create(_row(LLMProvider, "new"))
        sp.sealer = Sealer(SecretKey.from_text(KEY3))
        await sp.get_storage(Secret).create(_row(Secret, "lost"))
        await sp.set_key_state(KeyState(key_id=_id(KEY2), pending=[_id(KEY)]))


async def _assert_change_finished(config: AppConfig) -> None:
    async with _provider(config) as sp:
        stored = await open_storage(config, sp)
        for row_id in ("old", "new"):
            provider = await sp.get_storage(LLMProvider).get(row_id)
            assert provider.config.api_key.get_secret_value() == SECRET, row_id
        for name in ("by_old_key", "by_session"):
            token = (await sp.get_storage(Secret).get(name)).value.get_secret_value()
            assert stored.box.decrypt(token) == "tok", name
        assert await sp.get_storage(Secret).get("lost") is None
        assert await sp.get_storage(Secret).get("by_nobody") is None
        assert (await sp.get_key_state()).pending == []


def test_forget_during_a_key_change_keeps_what_either_key_opens(tmp_path, monkeypatch) -> None:
    asyncio.run(_seed_half_changed(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", KEY2)
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY_OLD", KEY)
    monkeypatch.setenv("PRIMER_AUTH__SESSION_SECRET", SESSION)

    result = _run(tmp_path, "forget", "--yes")

    assert result.exit_code == 0 and "Keep the old key" in result.output, result.output
    state = asyncio.run(_state(_config(tmp_path)))
    assert (state.key_id, state.pending) == (_id(KEY2), ["plain", _id(KEY)])
    asyncio.run(_assert_change_finished(_config(tmp_path, encryption_key=KEY2, encryption_key_old=KEY)))


async def _break_row(config: AppConfig) -> None:
    async with _provider(config) as sp:
        raw = dict(await sp.raw_rows(LLMProvider))["llm"]
        assert await sp.write_raw(LLMProvider, "llm", raw, {**raw, "limits": 1})


def test_forget_names_and_leaves_a_row_that_does_not_read(tmp_path, monkeypatch) -> None:
    asyncio.run(_encrypted(_config(tmp_path, encryption_key=KEY)))
    asyncio.run(_break_row(_config(tmp_path)))
    before = asyncio.run(_raw(_config(tmp_path), LLMProvider, "llm"))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", KEY2)

    result = _run(tmp_path, "forget", "--yes")

    assert result.exit_code == 1 and "cannot be emptied, left as it is" in result.output
    assert asyncio.run(_raw(_config(tmp_path), LLMProvider, "llm")) == before
    assert asyncio.run(_state(_config(tmp_path))).key_id == _id(KEY2)


@pytest.mark.parametrize(("command", "key"), [("forget", KEY2), ("off", KEY)])
def test_a_row_another_process_changed_is_read_again(tmp_path, monkeypatch, command, key) -> None:
    asyncio.run(_encrypted(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", key)
    before = asyncio.run(_raw(_config(tmp_path), LLMProvider, "llm"))
    write, beaten = SqliteStorageProvider.write_raw, []

    async def beaten_once(self, model, row_id, old, new) -> bool:
        if model is LLMProvider and not beaten:
            beaten.append(row_id)
            return False
        return await write(self, model, row_id, old, new)

    with monkeypatch.context() as patch:
        patch.setattr(SqliteStorageProvider, "write_raw", beaten_once)
        result = _run(tmp_path, command, "--yes")

    assert beaten == ["llm"] and result.exit_code == 0, result.output
    assert asyncio.run(_raw(_config(tmp_path), LLMProvider, "llm")) != before


@pytest.mark.parametrize(("command", "key"), [("forget", KEY2), ("off", KEY)])
def test_rows_that_keep_changing_stop_the_command(tmp_path, monkeypatch, command, key) -> None:
    asyncio.run(_encrypted(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", key)

    async def beaten(self, *args) -> bool:
        return False

    monkeypatch.setattr(SqliteStorageProvider, "write_raw", beaten)
    result = _run(tmp_path, command, "--yes")

    assert result.exit_code == 1 and "rows changed while this ran" in result.output
    assert asyncio.run(_state(_config(tmp_path))).key_id == _id(KEY)


async def _assert_plain(config: AppConfig, box: SecretBox) -> None:
    """A provider with no key, as an older primer is, reads every row; ``box`` is the one it would build."""
    async with _provider(config) as sp:
        assert await sp.get_key_state() is None
        assert await sp.raw_session_secret() == SESSION
        for model in stored_secret_models():
            for row_id, raw in await sp.raw_rows(model):
                assert not key_ids_in(raw), model.__name__
                assert await sp.get_storage(model).get(row_id) is not None
        token = (await sp.get_storage(Secret).get("s")).value.get_secret_value()
        assert box.decrypt(token) == "tok"


@pytest.mark.parametrize(
    ("key", "configured", "theirs"),
    [(KEY, None, KEY), (None, None, SESSION), (None, KEY3, KEY3)],
    ids=["variable", "key file", "key file and a configured session secret"],
)
def test_off_writes_every_row_plain_for_an_older_primer(tmp_path, monkeypatch, key, configured, theirs) -> None:
    config = _config(tmp_path, encryption_key=key)
    asyncio.run(_encrypted(config))
    asyncio.run(_seed_every_model(config))
    if key is not None:
        monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", key)
    if configured is not None:
        monkeypatch.setenv("PRIMER_AUTH__SESSION_SECRET", configured)

    result = _run(tmp_path, "off", "--yes")

    assert result.exit_code == 0, result.output
    assert "even when it finds no key" in result.output
    asyncio.run(_assert_plain(_config(tmp_path), SecretBox.from_key_material(theirs)))


async def _drop_session_secret(config: AppConfig) -> None:
    async with _provider(config) as sp:
        assert await sp.write_raw_session_secret(await sp.raw_session_secret(), None)


@pytest.mark.parametrize("has_session", [True, False], ids=["session secret", "no session secret"])
def test_off_stopped_halfway_is_undone_by_the_next_start(tmp_path, monkeypatch, has_session) -> None:
    """With no session secret, ``off`` makes the one it seals the named secrets under."""
    config = _config(tmp_path)
    asyncio.run(_encrypted(config))  # primer's own key file
    if not has_session:
        asyncio.run(_drop_session_secret(config))
    write_raw = SqliteStorageProvider.write_raw

    async def stop(self, model, *args) -> bool:
        written = await write_raw(self, model, *args)
        if model is Secret:
            raise RuntimeError("stopped")
        return written

    with monkeypatch.context() as patch:
        patch.setattr(SqliteStorageProvider, "write_raw", stop)
        assert _run(tmp_path, "off", "--yes").exit_code == 1

    assert asyncio.run(_state(config)).pending == ["plain"]  # so that the start removes the plain copies too
    stored = asyncio.run(_start(config))
    assert stored.status.encrypted and asyncio.run(_state(config)).pending == []
    assert (stored.session_secret == SESSION) is has_session
    asyncio.run(_assert_opens(config, stored.box, stored.session_secret))
    assert all(key_ids_in(asyncio.run(_raw(config, *row))) for row in ((LLMProvider, "llm"), (Secret, "s")))


def test_off_refuses_a_row_no_key_opens(tmp_path, monkeypatch) -> None:
    asyncio.run(_encrypted(_config(tmp_path, encryption_key=KEY)))
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", KEY2)
    before = asyncio.run(_snapshot(_config(tmp_path)))

    result = _run(tmp_path, "off", "--yes")

    assert result.exit_code == 1 and "primer encryption forget" in result.output
    assert "LLMProvider 'llm': does not open" in result.output
    assert asyncio.run(_snapshot(_config(tmp_path))) == before


def test_off_has_nothing_to_do_on_a_database_that_is_not_encrypted(tmp_path) -> None:
    asyncio.run(_seed(_config(tmp_path)))

    result = _run(tmp_path, "off", "--yes")

    assert result.exit_code == 0 and "Nothing to turn off" in result.output
