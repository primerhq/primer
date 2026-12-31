"""Where the key that encrypts stored secrets comes from, and how primer makes its own key file."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from primer.api.config import AppConfig
from primer.model.except_ import ConfigError
from primer.model.providers.storage import PostgresConfig, SqliteConfig, StorageProviderConfig, StorageProviderType
from primer.secret.encryption_key import find_key, key_file_for, key_files, make_key_file


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("ENCRYPTION_KEY", "ENCRYPTION_KEY_FILE", "ENCRYPTION_KEY_OLD"):
        monkeypatch.delenv(f"PRIMER_{name}", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _sqlite(path: Path | str, **fields) -> AppConfig:
    db = StorageProviderConfig(provider=StorageProviderType.SQLITE, config=SqliteConfig(path=Path(path)))
    return AppConfig(db=db, **fields)


def _postgres(**fields) -> AppConfig:
    database = PostgresConfig(hostname="db.invalid", port=6000, username="u", password="p", database="d")
    return AppConfig(db=StorageProviderConfig(provider=StorageProviderType.POSTGRES, config=database), **fields)


def test_where_the_key_file_is(tmp_path) -> None:
    assert key_file_for(_sqlite(tmp_path / "data" / "p.sqlite")) == tmp_path / "data" / "encryption.key"
    assert key_file_for(AppConfig()) == Path.home() / ".primer" / "db" / "encryption.key"
    assert key_file_for(_postgres(home_dir=str(tmp_path))) == tmp_path / "keys" / "encryption.key"
    assert key_file_for(_sqlite(":memory:")) is None


def test_the_variable_wins_over_the_named_file_which_wins_over_primers_own(tmp_path) -> None:
    own, named = tmp_path / "encryption.key", tmp_path / "named"
    db = tmp_path / "p.sqlite"
    assert find_key(_sqlite(db)) is None
    own.write_text("own-key\n")
    named.write_text(" named-key \n")

    assert find_key(_sqlite(db)) == ("own-key", "file", own)
    assert find_key(_sqlite(db, encryption_key_file=named)) == ("named-key", "file", named)
    found = find_key(_sqlite(db, encryption_key="variable-key", encryption_key_file=named))
    assert found == ("variable-key", "variable", None)
    assert "variable-key" not in repr(found) and "variable-key" not in str(found)


@pytest.mark.parametrize(
    ("content", "said"), [(None, "cannot be read"), ("", "is empty"), ("  \n", "is empty")],
    ids=["missing", "empty", "blank"],
)
def test_a_named_key_file_that_holds_no_key_is_refused(tmp_path, content, said) -> None:
    named = tmp_path / "named"
    if content is not None:
        named.write_text(content)

    with pytest.raises(ConfigError, match=said):
        find_key(_sqlite(tmp_path / "p.sqlite", encryption_key_file=named))


def test_an_empty_key_file_of_primers_own_is_refused_not_replaced(tmp_path) -> None:
    (tmp_path / "encryption.key").write_text("")

    with pytest.raises(ConfigError, match="is empty"):
        find_key(_sqlite(tmp_path / "p.sqlite"))


@pytest.mark.parametrize("hard_links", [True, False], ids=["hard links", "no hard links"])
def test_a_made_key_is_private_and_never_overwritten(tmp_path, monkeypatch, hard_links) -> None:
    path = tmp_path / "keys" / "encryption.key"
    path.parent.mkdir(mode=0o700)
    (path.parent / "encryption.key.part").write_text("left by a start that was killed")
    if not hard_links:

        def refused(*_args) -> None:
            raise PermissionError("no hard links here")

        monkeypatch.setattr(os, "link", refused)

    made = make_key_file(path)

    assert made.source == "made" and len(made.text) == 64 and int(made.text, 16) >= 0
    assert path.read_text() == f"{made.text}\n" and path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["encryption.key"]
    again = make_key_file(path)
    assert (again.text, again.source) == (made.text, "file")
    assert path.read_text() == f"{made.text}\n"


def test_the_folder_of_a_new_key_is_private(tmp_path) -> None:
    path = tmp_path / "home" / "keys" / "encryption.key"

    make_key_file(path)

    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_every_file_that_can_hold_the_key(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "linked").symlink_to(real)
    config = _sqlite(tmp_path / "linked" / "p.sqlite", encryption_key="k" * 32, encryption_key_file=real / "named")

    assert key_files(config) == (
        real.resolve() / "encryption.key", real.resolve() / "encryption.key.part", real.resolve() / "named",
    )
    assert key_files(_sqlite(":memory:")) == ()


@pytest.mark.parametrize("name", ["encryption_key", "encryption_key_file", "encryption_key_old"])
def test_an_empty_variable_counts_as_unset(monkeypatch, name) -> None:
    """Compose writes ``${VAR:-}`` as an empty variable."""
    monkeypatch.setenv(f"PRIMER_{name.upper()}", "")

    assert getattr(AppConfig(), name) is None


def test_the_settings_are_read_from_their_variables_and_never_shown(monkeypatch) -> None:
    assert (AppConfig().encryption_key, AppConfig().encryption_key_file, AppConfig().encryption_key_old) == (
        None, None, None,
    )
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY", "visible-nowhere-0123456789")
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY_FILE", "/run/secrets/key")
    monkeypatch.setenv("PRIMER_ENCRYPTION_KEY_OLD", "hidden-as-well-0123456789")

    config = AppConfig()

    assert config.encryption_key.get_secret_value() == "visible-nowhere-0123456789"
    assert config.encryption_key_old.get_secret_value() == "hidden-as-well-0123456789"
    assert config.encryption_key_file == Path("/run/secrets/key")
    shown = repr(config) + config.model_dump_json() + str(config.model_dump(mode="json"))
    assert "visible-nowhere" not in shown and "hidden-as-well" not in shown
