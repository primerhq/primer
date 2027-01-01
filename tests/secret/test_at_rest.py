"""The start: which keys open a database, what is sealed, and that a start killed anywhere is finished by the next."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from primer.api.config import AppConfig, AuthConfig
from primer.common.secret_box import SecretBox
from primer.events import registry
from primer.model.except_ import ConfigError, ProviderError
from primer.model.providers.llm import LLMProvider
from primer.model.providers.storage import SqliteConfig, StorageProviderConfig, StorageProviderType
from primer.model.secret import Secret
from primer.secret import at_rest
from primer.secret.at_rest import open_storage, stored_secret_models
from primer.storage.migrations import LATEST_VERSION
from primer.storage.sealing import KeyState, Sealer, SecretKey, key_ids_in
from primer.storage.sqlite import SqliteStorageProvider
from tests.storage.test_sealed_rows import SAMPLES, SECRET

KEY = "a-made-up-key-for-these-tests-0123456789"
KEY2 = "a-second-made-up-key-for-these-tests-0123"
KEY3 = "a-third-made-up-key-for-these-tests-01234"
SESSION = "the-session-secret-of-an-install-without-a-key"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path, caplog):
    names = ("ENCRYPTION_KEY", "ENCRYPTION_KEY_FILE", "ENCRYPTION_KEY_OLD", "AUTH__SESSION_SECRET", "SESSION_SECRET")
    for name in names:
        monkeypatch.delenv(f"PRIMER_{name}", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(registry, "_EVENT_KINDS", dict(registry._EVENT_KINDS))  # noqa: SLF001
    monkeypatch.setattr(registry, "_KIND_BY_MODEL", dict(registry._KIND_BY_MODEL))  # noqa: SLF001
    registry.register_event_kind("llm_provider", LLMProvider)
    caplog.set_level(logging.INFO)
    yield
    logged = "\n".join(logging.Formatter().format(record) for record in caplog.get_records("call"))
    for key in (KEY, KEY2, KEY3):
        assert key not in logged


def _config(tmp_path: Path, **fields) -> AppConfig:
    sqlite = SqliteConfig(path=tmp_path / "p.sqlite")
    return AppConfig(db=StorageProviderConfig(provider=StorageProviderType.SQLITE, config=sqlite), **fields)


@contextlib.asynccontextmanager
async def _provider(config: AppConfig) -> AsyncIterator[SqliteStorageProvider]:
    sp = SqliteStorageProvider(config.db.config)
    await sp.initialize()
    try:
        yield sp
    finally:
        await sp.aclose()


async def _start(config: AppConfig):
    async with _provider(config) as sp:
        return await open_storage(config, sp)


async def _seed(config: AppConfig) -> None:
    """An install that runs without a key: a provider, the session secret and a token the session secret sealed."""
    async with _provider(config) as sp:
        await sp.set_schema_version(LATEST_VERSION, migrated_at=datetime.now(UTC))
        await sp.get_storage(LLMProvider).create(LLMProvider.model_validate({"id": "llm", **SAMPLES[LLMProvider]}))
        await sp.set_session_secret(SESSION)
        token = SecretBox.from_key_material(SESSION).encrypt("tok")
        await sp.get_storage(Secret).create(Secret(id="s", name="s", description="d", value=token))


async def _raw(config: AppConfig, model, row_id: str) -> dict:
    async with _provider(config) as sp:
        return dict(await sp.raw_rows(model))[row_id]


async def _state(config: AppConfig):
    async with _provider(config) as sp:
        return await sp.get_key_state()


def _under(key: str) -> set[str]:
    return {SecretKey.from_text(key).id[:8]}


async def _assert_all_under(config: AppConfig, key: str) -> None:
    async with _provider(config) as sp:
        for model, row_id in ((LLMProvider, "llm"), (Secret, "s")):
            assert key_ids_in(dict(await sp.raw_rows(model))[row_id]) == _under(key), model.__name__
        assert key_ids_in(await sp.raw_session_secret()) == _under(key)


async def _assert_opens(config: AppConfig, box: SecretBox, session: str = SESSION) -> None:
    """The rows, the session secret and the token read back as they were before there was any key."""
    async with _provider(config) as sp:
        await open_storage(config, sp)
        provider = await sp.get_storage(LLMProvider).get("llm")
        assert provider.config.api_key.get_secret_value() == SECRET
        assert (await sp.get_system_state()).session_secret == session
        token = (await sp.get_storage(Secret).get("s")).value.get_secret_value()
        assert box.decrypt(token) == "tok"


async def test_a_new_sqlite_install_makes_a_key_and_seals_with_it(tmp_path, caplog) -> None:
    config = _config(tmp_path)
    stored = await _start(config)

    path = tmp_path / "encryption.key"
    text = path.read_text().strip()
    assert path.stat().st_mode & 0o777 == 0o600 and text not in caplog.text
    state = await _state(config)
    assert (state.key_id, state.pending) == (SecretKey.from_text(text).id, [])
    assert stored.status.model_dump() == {
        "encrypted": True, "source": "made", "path": str(path), "old_key_can_go": False,
    }
    async with _provider(config) as sp:
        assert key_ids_in(await sp.raw_session_secret()) == _under(text)
    assert (await _start(config)).status.source == "made"  # the same file is still primer's own on the next start
    assert path.read_text().strip() == text


async def test_without_a_key_and_without_a_sqlite_file_nothing_is_sealed(fake_storage_provider, caplog) -> None:
    stored = await open_storage(AppConfig(), fake_storage_provider)
    again = await open_storage(AppConfig(), fake_storage_provider)

    assert again.box.decrypt(stored.box.encrypt("tok")) == "tok"  # the session secret's box, the same after a restart
    assert stored.status.model_dump() == {"encrypted": False, "source": None, "path": None, "old_key_can_go": False}
    assert "primer encryption on" in caplog.text
    assert await fake_storage_provider.get_key_state() is None
    assert SecretBox.from_key_material(stored.session_secret).decrypt(stored.box.encrypt("tok")) == "tok"
    assert not (Path.home() / ".primer").exists()


@pytest.mark.parametrize("routers", [True, False], ids=["server", "primer init"])
async def test_the_first_key_seals_what_was_written_before(tmp_path, routers) -> None:
    config = _config(tmp_path, encryption_key=KEY)
    await _seed(config)
    if not routers:
        registry._reset_for_test()  # noqa: SLF001

    stored = await _start(config)

    await _assert_all_under(config, KEY)
    assert (await _state(config)).pending == []
    assert stored.status.model_dump() == {
        "encrypted": True, "source": "variable", "path": None, "old_key_can_go": False,
    }
    async with _provider(config) as sp:
        events = await sp.get_event_store().read_after(0, entity_kind="llm_provider")
        assert events and SECRET not in str([event.payload for event in events])
    disk = b"".join(path.read_bytes() for path in tmp_path.glob("p.sqlite*"))
    assert disk and SECRET.encode() not in disk
    # The token the old box sealed is now sealed with the key, so a box without the session secret opens it.
    await _assert_opens(config, SecretBox.from_key_material(KEY))


@pytest.mark.parametrize("old", [None, KEY], ids=["no old key", "the same key as the old one"])
async def test_a_start_with_the_recorded_key_rewrites_nothing(tmp_path, old) -> None:
    config = _config(tmp_path, encryption_key=KEY)
    await _seed(config)
    await _start(config)
    before = await _raw(config, LLMProvider, "llm"), await _raw(config, Secret, "s")

    await _start(_config(tmp_path, encryption_key=KEY, encryption_key_old=old))

    assert (await _raw(config, LLMProvider, "llm"), await _raw(config, Secret, "s")) == before
    assert (await _state(config)).pending == []


@pytest.mark.parametrize(
    ("fields", "said"),
    [({}, "no key was found"), ({"encryption_key": KEY2}, "the key given has the id")],
    ids=["no key", "another key"],
)
async def test_a_database_the_keys_cannot_open_is_refused_and_left_alone(tmp_path, fields, said) -> None:
    await _start(_config(tmp_path, encryption_key=KEY))
    before = await _state(_config(tmp_path))

    with pytest.raises(ConfigError, match=said) as caught:
        await _start(_config(tmp_path, **fields))

    assert SecretKey.from_text(KEY).id in str(caught.value) and "primer encryption forget" in str(caught.value)
    assert await _state(_config(tmp_path)) == before
    assert not (tmp_path / "encryption.key").exists()


async def test_a_key_change_with_the_old_key_given(tmp_path, caplog) -> None:
    await _seed(_config(tmp_path, encryption_key=KEY))
    await _start(_config(tmp_path, encryption_key=KEY))

    stored = await _start(_config(tmp_path, encryption_key=KEY2, encryption_key_old=KEY))

    await _assert_all_under(_config(tmp_path), KEY2)
    assert stored.status.old_key_can_go and "PRIMER_ENCRYPTION_KEY_OLD can be removed" in caplog.text
    await _assert_opens(_config(tmp_path, encryption_key=KEY2), SecretBox.from_key_material(KEY2))


async def test_the_made_key_file_is_the_old_key_by_itself(tmp_path, caplog) -> None:
    """A key set on a SQLite install that runs on its own key file: both keys are there, so no setting names the old."""
    await _seed(_config(tmp_path))
    await _start(_config(tmp_path))
    path = tmp_path / "encryption.key"
    made = path.read_text()

    stored = await _start(_config(tmp_path, encryption_key=KEY))

    await _assert_all_under(_config(tmp_path), KEY)
    assert stored.status.old_key_can_go and f"{path} is not needed any more" in caplog.text
    assert path.read_text() == made and made.strip() not in caplog.text


@pytest.mark.parametrize("text", ["", KEY3], ids=["empty", "a third key"])
async def test_a_useless_key_file_opens_nothing_and_stops_nothing(tmp_path, text) -> None:
    await _start(_config(tmp_path, encryption_key=KEY))
    (tmp_path / "encryption.key").write_text(text)

    await _start(_config(tmp_path, encryption_key=KEY))
    with pytest.raises(ConfigError, match="the key given has the id"):
        await _start(_config(tmp_path, encryption_key=KEY2))


@pytest.mark.parametrize("own_file", [False, True], ids=["old key set", "own key file"])
async def test_what_a_process_with_the_old_key_writes_after_the_change_is_sealed_again(tmp_path, own_file) -> None:
    first = _config(tmp_path, encryption_key=None if own_file else KEY)
    await _start(first)
    changed = _config(tmp_path, encryption_key=KEY2, encryption_key_old=None if own_file else KEY)
    await _start(changed)
    old = (tmp_path / "encryption.key").read_text().strip() if own_file else KEY
    async with _provider(first) as sp:
        sp.sealer = Sealer(SecretKey.from_text(old))
        value = SecretBox.from_key_material(old).encrypt("tok")
        await sp.get_storage(Secret).create(Secret(id="late", name="late", description="d", value=value))

    await _start(changed)

    async with _provider(changed) as sp:
        sp.sealer = Sealer(SecretKey.from_text(KEY2))
        value = (await sp.get_storage(Secret).get("late")).value.get_secret_value()
    assert SecretBox.from_key_material(KEY2).decrypt(value) == "tok"


async def test_a_key_changed_by_another_process_during_the_start_ends_it(tmp_path, monkeypatch) -> None:
    config = _config(tmp_path, encryption_key=KEY)
    prepare = at_rest.prepare_storage

    async def changed_meanwhile(sp) -> None:
        await prepare(sp)
        await sp.set_key_state(KeyState(key_id=SecretKey.from_text(KEY2).id))

    monkeypatch.setattr(at_rest, "prepare_storage", changed_meanwhile)
    with pytest.raises(ConfigError, match="another process changed the encryption key"):
        await _start(config)


@pytest.mark.parametrize("change", [False, True], ids=["first key", "key change"])
async def test_a_file_that_cannot_be_rewritten_never_stops_a_start(tmp_path, caplog, change) -> None:
    await _seed(_config(tmp_path))
    config = _config(tmp_path, encryption_key=KEY)
    if change:
        await _start(config)
        config = _config(tmp_path, encryption_key=KEY2, encryption_key_old=KEY)
    tried = []
    async with _provider(config) as sp:

        async def locked() -> None:
            tried.append(True)
            raise ProviderError("database is locked")

        sp.drop_old_copies = locked
        stored = await open_storage(config, sp)

    if change:
        # Only the first sealing rewrites the file, so an old key is never needed because of the file.
        assert not tried and (await _state(config)).pending == [] and stored.status.old_key_can_go
        return
    assert (await _state(config)).pending == ["plain"] and "could not be removed from disk" in caplog.text
    await _assert_all_under(config, KEY)
    await _start(config)
    assert (await _state(config)).pending == []


def _killed_after(sp: SqliteStorageProvider, writes: int) -> None:
    real, left = sp.write_raw, [writes]

    async def write_raw(*args):
        if not left[0]:
            raise RuntimeError("killed")
        left[0] -= 1
        return await real(*args)

    sp.write_raw = write_raw


@pytest.mark.parametrize("change", [False, True], ids=["first key", "key change"])
async def test_a_start_killed_between_two_rows_is_finished_by_the_next(tmp_path, change) -> None:
    await _seed(_config(tmp_path))
    config = _config(tmp_path, encryption_key=KEY)
    if change:
        await _start(config)
        config = _config(tmp_path, encryption_key=KEY2, encryption_key_old=KEY)
    async with _provider(config) as sp:
        _killed_after(sp, 1)
        with pytest.raises(RuntimeError, match="killed"):
            await open_storage(config, sp)
    assert (await _state(config)).pending == ([SecretKey.from_text(KEY).id] if change else ["plain"])

    await _start(config)

    await _assert_all_under(config, KEY2 if change else KEY)
    assert (await _state(config)).pending == []


async def test_a_start_killed_after_the_state_was_recorded_is_finished_by_the_next(tmp_path, monkeypatch) -> None:
    config = _config(tmp_path, encryption_key=KEY)
    await _seed(config)

    async def killed(_sp) -> None:
        raise RuntimeError("killed")

    with monkeypatch.context() as patch:
        patch.setattr(at_rest, "prepare_storage", killed)
        with pytest.raises(RuntimeError, match="killed"):
            await _start(config)
    assert (await _state(config)).pending == ["plain"]

    await _start(config)

    await _assert_all_under(config, KEY)


async def test_a_second_key_change_waits_until_the_first_is_finished(tmp_path) -> None:
    await _seed(_config(tmp_path))
    await _start(_config(tmp_path, encryption_key=KEY))
    second = _config(tmp_path, encryption_key=KEY2, encryption_key_old=KEY)
    async with _provider(second) as sp:
        _killed_after(sp, 1)
        with pytest.raises(RuntimeError, match="killed"):
            await open_storage(second, sp)

    with pytest.raises(ConfigError, match="A key change is not finished"):
        await _start(_config(tmp_path, encryption_key=KEY3, encryption_key_old=KEY2))

    await _start(second)
    await _assert_all_under(second, KEY2)


async def test_a_write_another_process_beat_is_done_again(tmp_path) -> None:
    config = _config(tmp_path, encryption_key=KEY)
    await _seed(config)
    async with _provider(config) as sp:
        real, lost = sp.write_raw, []

        async def write_raw(*args):
            if not lost:
                lost.append(args)
                return False
            return await real(*args)

        sp.write_raw = write_raw
        await open_storage(config, sp)

    await _assert_all_under(config, KEY)


async def test_a_row_that_does_not_read_is_left_and_the_rest_is_sealed(tmp_path, caplog) -> None:
    config = _config(tmp_path, encryption_key=KEY)
    await _seed(config)
    async with _provider(config) as sp:
        await sp.connection.execute("""INSERT INTO llmprovider (id, data) VALUES ('broken', '{"provider": "no"}')""")
        await sp.connection.commit()

    await _start(config)

    assert await _raw(config, LLMProvider, "broken") == {"provider": "no"}
    assert "'broken' does not read" in caplog.text
    await _assert_all_under(config, KEY)


@pytest.mark.parametrize("late", [False, True], ids=["before the change", "after it"])
@pytest.mark.parametrize("copied", [False, True], ids=["does not read", "copied from another row"])
async def test_a_row_left_under_the_old_key_keeps_that_key_needed(tmp_path, caplog, copied, late) -> None:
    config = _config(tmp_path, encryption_key=KEY)
    changed = _config(tmp_path, encryption_key=KEY2, encryption_key_old=KEY)
    await _seed(config)
    await _start(config)
    left = await _raw(config, LLMProvider, "llm")  # sealed for the row "llm", so it opens in no other
    if not copied:
        left = {"provider": "no", "config": {"api_key": Sealer(SecretKey.from_text(KEY)).seal_text(
            "llmprovider", "left", "config", "api_key", value=SECRET,
        )}}
    if late:
        await _start(changed)
    async with _provider(config) as sp:
        await sp.connection.execute("INSERT INTO llmprovider (id, data) VALUES ('left', ?)", (json.dumps(left),))
        await sp.connection.commit()
    caplog.clear()

    stored = await _start(changed)

    assert await _raw(changed, LLMProvider, "left") == left
    assert (await _state(changed)).pending == [SecretKey.from_text(KEY).id]
    assert not stored.status.old_key_can_go
    assert "keep it set" in caplog.text and "can be removed" not in caplog.text
    await _assert_all_under(changed, KEY2)


async def test_two_services_starting_together_use_one_key(tmp_path) -> None:
    config = _config(tmp_path)

    async with _provider(config) as one, _provider(config) as other:
        first, second = await asyncio.gather(open_storage(config, one), open_storage(config, other))

    assert second.box.decrypt(first.box.encrypt("tok")) == "tok"
    assert first.session_secret == second.session_secret
    assert (await _state(config)).key_id == SecretKey.from_text((tmp_path / "encryption.key").read_text().strip()).id


async def test_a_named_key_file(tmp_path) -> None:
    named = tmp_path / "mounted-key"
    named.write_text(KEY + "\n")

    by_hand = AuthConfig(session_secret="a-session-secret-set-by-hand-0123456789")

    stored = await _start(_config(tmp_path, encryption_key_file=named, auth=by_hand))

    assert stored.session_secret == by_hand.session_secret
    assert SecretBox.from_key_material(KEY).decrypt(stored.box.encrypt("tok")) == "tok"  # the key, not that secret
    assert (stored.status.source, stored.status.path) == ("file", str(named))
    assert (await _state(_config(tmp_path))).key_id == SecretKey.from_text(KEY).id


@pytest.mark.parametrize(
    ("fields", "new_install", "refused"),
    [
        ({"encryption_key": "s" * 20}, True, "PRIMER_ENCRYPTION_KEY must be at least 32"),
        ({"encryption_key": "s" * 20}, False, None),
        ({"encryption_key": "s" * 16}, False, None),
        ({"encryption_key": "s" * 15}, False, "PRIMER_ENCRYPTION_KEY must be at least 16"),
        ({"auth": AuthConfig(session_secret="s" * 20)}, True, "the session secret must be at least 32"),
        ({"auth": AuthConfig(session_secret="s" * 20)}, False, None),
    ],
    ids=["new 20", "old 20", "old 16", "old 15", "new short session secret", "old short session secret"],
)
async def test_how_long_a_key_and_a_session_secret_set_by_hand_must_be(
    tmp_path, caplog, fields, new_install, refused,
) -> None:
    config = _config(tmp_path, **fields)
    if not new_install:
        await _seed(config)

    if refused is None:
        await _start(config)
        assert "is shorter than 32 characters" in caplog.text
        return
    with pytest.raises(ConfigError, match=refused) as caught:
        await _start(config)
    assert "s" * 15 not in str(caught.value)
    # Nothing was recorded, so the next start with a long one is not held to the short one.
    assert await _state(_config(tmp_path)) is None
    await _start(_config(tmp_path, encryption_key=KEY))


def test_every_model_with_a_secret_is_sealed_at_the_start() -> None:
    assert set(stored_secret_models()) == set(SAMPLES)


def test_every_change_event_of_a_model_with_a_secret_is_masked_at_the_first_sealing() -> None:
    """``primer init`` builds no router, so the kinds are listed; this reads what the server registers."""
    code = (
        "from primer.api.app import create_app\n"
        "from primer.api.config import AppConfig\n"
        "from primer.events.registry import kind_for_model\n"
        "from primer.secret.at_rest import _SECRET_EVENT_KINDS, stored_secret_models\n"
        "create_app(AppConfig())\n"
        "kinds = {kind for model in stored_secret_models() if (kind := kind_for_model(model))}\n"
        "assert kinds and kinds <= _SECRET_EVENT_KINDS, kinds\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=240)
