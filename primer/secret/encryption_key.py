"""Where the key that encrypts stored secrets comes from: a variable, a named file, or primer's own key file."""

from __future__ import annotations

import contextlib
import os
import secrets
from pathlib import Path
from typing import Literal, NamedTuple

from primer.api.config import AppConfig, default_sqlite_path
from primer.model.except_ import ConfigError
from primer.model.providers.storage import StorageProviderType

__all__ = ["KEY_FILE_NAME", "FoundKey", "find_key", "key_file_for", "key_files", "make_key_file", "read_key_file"]

KEY_FILE_NAME = "encryption.key"


class FoundKey(NamedTuple):
    """A key text and where it came from. ``repr`` leaves the text out."""

    text: str
    source: Literal["variable", "file", "made"]
    path: Path | None

    def __repr__(self) -> str:
        return f"FoundKey(source={self.source!r}, path={self.path!r})"


def key_file_for(config: AppConfig) -> Path | None:
    """Primer's own key file: beside the SQLite database (both are kept or lost together), in ``<home_dir>/keys/`` with
    Postgres (a folder a volume can hold); ``None`` for an in-memory database.
    """
    db = config.db
    if db is not None and db.provider is StorageProviderType.POSTGRES:
        return Path(config.home_dir).expanduser() / "keys" / KEY_FILE_NAME
    database = default_sqlite_path() if db is None else db.config.path.expanduser()
    return None if str(database) == ":memory:" else database.parent / KEY_FILE_NAME


def key_files(config: AppConfig) -> tuple[Path, ...]:
    """Every file that can hold the key, as named: workspace commands may open none of them. Primer's own is listed even
    when the key comes from elsewhere (an old one can still lie there).
    """
    own = key_file_for(config)
    paths = (own, None if own is None else _part_of(own), config.encryption_key_file)
    return tuple(path.expanduser().absolute() for path in paths if path is not None)


def find_key(config: AppConfig) -> FoundKey | None:
    """``PRIMER_ENCRYPTION_KEY``, else the file ``PRIMER_ENCRYPTION_KEY_FILE`` names, else primer's own key file."""
    if config.encryption_key is not None:
        return FoundKey(config.encryption_key.get_secret_value(), "variable", None)
    if config.encryption_key_file is not None:
        path = config.encryption_key_file.expanduser()
        return FoundKey(read_key_file(path), "file", path)
    path = key_file_for(config)
    if path is None or not os.path.lexists(path):
        return None
    return FoundKey(read_key_file(path), "file", path)


def read_key_file(path: Path) -> str:
    """The key in ``path``; :class:`ConfigError` when it is missing, unreadable or empty."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"the encryption key file {path} cannot be read ({type(exc).__name__})") from None
    if not text:
        raise ConfigError(f"the encryption key file {path} is empty")
    return text


def make_key_file(path: Path) -> FoundKey:
    """A new key in ``path``, readable by this user only; a file already there is kept and its key returned.

    Call under ``migration_lock``. Written beside and linked into place, so a start killed halfway leaves no empty key
    file (a file system without hard links is written directly).
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = _part_of(path)
    part.unlink(missing_ok=True)
    text = secrets.token_hex(32)
    _write_new(part, text)
    try:
        os.link(part, path)
    except OSError:
        if os.path.lexists(path):
            return FoundKey(read_key_file(path), "file", path)
        _write_new(path, text)  # a file system without hard links
    finally:
        part.unlink(missing_ok=True)
    _sync_folder(path.parent)
    return FoundKey(text, "made", path)


def _part_of(path: Path) -> Path:
    return path.with_name(f"{path.name}.part")


def _write_new(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(f"{text}\n")
        file.flush()
        os.fsync(file.fileno())


def _sync_folder(folder: Path) -> None:
    """The new name must survive a power cut: rows are about to be sealed with this key."""
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        with contextlib.suppress(OSError):  # not every file system can sync a folder
            os.fsync(descriptor)
    finally:
        os.close(descriptor)
