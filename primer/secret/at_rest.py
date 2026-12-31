"""What a start does about stored secrets: take the keys, refuse a database they cannot open, seal what is still plain.

The key and the recorded state, then later the rows, are handled under ``migration_lock`` (``prepare_storage`` takes it
itself in between). A start killed anywhere is finished by the next one. No key text is ever logged or put in an error.
"""

from __future__ import annotations

import dataclasses
import functools
import importlib
import logging
import pkgutil
from collections.abc import Callable
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import BaseModel, ValidationError

import primer.model
from primer.api.config import AppConfig
from primer.auth.secret import resolve_session_secret
from primer.common.secret_box import SecretBox
from primer.events.redaction import redact_payload
from primer.events.registry import kind_for_model
from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable, dump_for_storage, stored_row_context
from primer.model.except_ import ConfigError
from primer.secret.encryption_key import FoundKey, find_key, key_file_for, make_key_file, read_key_file
from primer.storage.migrations import check_database, prepare_storage
from primer.storage.sealing import SESSION_SECRET_PLACE, KeyState, SealError, Sealer, SecretKey, key_ids_in
from primer.storage.secret_fields import secret_fields_of
from primer.storage.sqlite import SqliteStorageProvider, _table_name_for

logger = logging.getLogger(__name__)

__all__ = ["EncryptionStatus", "StoredSecrets", "open_storage", "stored_secret_models"]

#: The shortest key text accepted at all, and the shortest one a new install takes: its length is its whole strength.
_MIN_KEY = 16
_MIN_NEW_KEY = 32
#: In ``KeyState.pending``: the first sealing is not finished (rows still plain, or replaced values still on disk).
_PLAIN = "plain"
_WRITE_ATTEMPTS = 3
#: The change-event kinds of the models that hold a secret. Routers register kinds, and ``primer init`` loads none.
_SECRET_EVENT_KINDS = frozenset({"embedding_provider", "llm_provider", "semantic_search_provider", "toolset"})


class EncryptionStatus(BaseModel):
    """What an admin is told about the stored secrets. ``made``: the key is in primer's own key file."""

    encrypted: bool
    source: Literal["variable", "file", "made"] | None
    path: str | None
    old_key_can_go: bool


class StoredSecrets(NamedTuple):
    """What the start hands on: the cookie-signing secret, the box for values sealed with it or the key, the status."""

    session_secret: str
    box: SecretBox
    status: EncryptionStatus


@dataclasses.dataclass(frozen=True)
class _Keys:
    """The keys this start runs with, and the state the database now records. ``old_file`` is primer's own key file
    when the old key was taken from it.
    """

    found: FoundKey | None = None
    old: str | None = dataclasses.field(default=None, repr=False)
    old_file: Path | None = None
    state: KeyState | None = None


@functools.cache
def stored_secret_models() -> tuple[type[Identifiable], ...]:
    """Every ``primer.model`` row that can hold a secret."""
    found: dict[str, type[Identifiable]] = {}
    for info in pkgutil.walk_packages(primer.model.__path__, "primer.model."):
        for value in vars(importlib.import_module(info.name)).values():
            if (
                isinstance(value, type) and issubclass(value, Identifiable)
                and value.__module__ == info.name and secret_fields_of(value)
            ):
                found[f"{info.name}.{value.__name__}"] = value
    return tuple(found[name] for name in sorted(found))


async def open_storage(config: AppConfig, sp: StorageProvider) -> StoredSecrets:
    """The start of ``primer api``, ``worker`` and ``init`` on an initialised provider: set its sealer, prepare the
    database and seal what is still plain. :class:`ConfigError` when the keys given cannot open the database.
    """
    async with sp.migration_lock():
        if await sp.get_key_state() is None:
            await check_database(sp)  # a database too old for this version is refused before anything is written
        keys = await _take_keys(config, sp)
    await prepare_storage(sp)
    session_secret = await resolve_session_secret(storage=sp, auth_config=config.auth)
    box = _box(keys, session_secret)
    state = keys.state
    if state is not None:
        async with sp.migration_lock():
            state = await _seal_stored(sp, box)
        _report(keys, state)
    return StoredSecrets(session_secret, box, _status(config, keys, state))


async def _take_keys(config: AppConfig, sp: StorageProvider) -> _Keys:
    """Decide which keys open this database, set the sealer and record the state. Under ``migration_lock``."""
    state = await sp.get_key_state()
    found = find_key(config)
    if state is None and found is None:
        path = key_file_for(config) if isinstance(sp, SqliteStorageProvider) else None
        if path is None:
            sp.sealer = Sealer()
            await _check_lengths(config, sp, None, no_state=True)
            logger.warning(
                "Stored secrets are not encrypted. Run `primer encryption on` on this server, then restart primer."
            )
            return _Keys()
        found = make_key_file(path)
        logger.info("made an encryption key at %s: keep a copy of this file outside this machine", path)
    if found is None:
        raise ConfigError(_refusal(config, state, None))
    if len(found.text) < _MIN_KEY:
        raise ConfigError(f"{_named(found)} must be at least {_MIN_KEY} characters")
    key = SecretKey.from_text(found.text)
    old, old_file = _old_key(config, state, found, key)
    old_key = None if old is None else SecretKey.from_text(old)
    recorded = KeyState(key_id=key.id, pending=[_PLAIN]) if state is None else _next_state(state, key, old_key)
    if recorded is None:
        raise ConfigError(_refusal(config, state, key.id))
    sp.sealer = Sealer(key, old=old_key)
    await _check_lengths(config, sp, found, no_state=state is None)
    if recorded != state:
        await sp.set_key_state(recorded)
    return _Keys(found=found, old=old, old_file=old_file, state=recorded)


def _old_key(
    config: AppConfig, state: KeyState | None, found: FoundKey, key: SecretKey,
) -> tuple[str | None, Path | None]:
    """``PRIMER_ENCRYPTION_KEY_OLD``, else primer's own key file when the key comes from elsewhere and the file holds
    a key the database still needs: both keys are in place, so no setting has to say so.
    """
    if config.encryption_key_old is not None and (text := config.encryption_key_old.get_secret_value()):
        return text, None
    own = key_file_for(config)
    if state is None or own is None or found.path == own or not own.is_file():
        return None, None
    try:
        text = read_key_file(own)
    except ConfigError:
        return None, None
    needed = {state.key_id, *state.pending} - {_PLAIN, key.id}
    return (text, own) if SecretKey.from_text(text).id in needed else (None, None)


def _next_state(state: KeyState, key: SecretKey, old: SecretKey | None) -> KeyState | None:
    """The state from this start on, or ``None`` when the keys given cannot open every row: rows may be under the
    recorded key and under each earlier one still pending, so a second change waits for the first.
    """
    held = {state.key_id, *state.pending} - {_PLAIN}
    if not held <= {key.id, None if old is None else old.id}:
        return None
    pending = [_PLAIN] if _PLAIN in state.pending else []
    return KeyState(key_id=key.id, pending=[*pending, *sorted(held - {key.id})])


def _named(found: FoundKey) -> str:
    return "PRIMER_ENCRYPTION_KEY" if found.source == "variable" else f"the key in {found.path}"


async def _check_lengths(config: AppConfig, sp: StorageProvider, found: FoundKey | None, *, no_state: bool) -> None:
    """A key or session secret set by hand is long enough on a new install, and warned about on one that runs."""
    by_hand = [] if found is None or found.source == "made" else [(_named(found), found.text)]
    if config.auth.session_secret:
        by_hand.append(("the session secret", config.auth.session_secret))
    short = [name for name, value in by_hand if len(value) < _MIN_NEW_KEY]
    if not short:
        return
    if no_state and (await sp.get_system_state()).last_migration_at is None:
        raise ConfigError(f"{short[0]} must be at least {_MIN_NEW_KEY} characters")
    for name in short:
        logger.warning("%s is shorter than %d characters: set a longer one", name, _MIN_NEW_KEY)


def _refusal(config: AppConfig, state: KeyState, key_id: str | None) -> str:
    own = key_file_for(config)
    looked = f"PRIMER_ENCRYPTION_KEY, PRIMER_ENCRYPTION_KEY_FILE ({config.encryption_key_file or 'not set'})"
    looked += "" if own is None else f", {own}"
    have = "no key was found" if key_id is None else f"the key given has the id {key_id}"
    earlier = ", ".join(p for p in state.pending if p != _PLAIN)
    unfinished = "" if not earlier else (
        f" A key change is not finished: start once with key {state.key_id} and, as PRIMER_ENCRYPTION_KEY_OLD, key "
        f"{earlier} before changing the key again."
    )
    return (
        f"the database is encrypted with key {state.key_id} and {have}. Looked at: {looked}.{unfinished} Give that key "
        "(to change it, the new one plus PRIMER_ENCRYPTION_KEY_OLD). If no copy of it exists, "
        "`primer encryption forget` removes what cannot be read."
    )


def _box(keys: _Keys, session_secret: str) -> SecretBox:
    """Seals with the key and also opens what the old key or the session secret sealed; with no key the session secret
    is the key.
    """
    if keys.found is None:
        return SecretBox.from_key_material(session_secret)
    older = [session_secret] if keys.old is None else [keys.old, session_secret]
    return SecretBox.from_key_material(keys.found.text, *older)


async def _seal_stored(sp: StorageProvider, box: SecretBox) -> KeyState:
    """Seal every secret still plain and, while something is pending, every sealed one again under the key in use.
    Returns the state now recorded. Under ``migration_lock``.
    """
    state = await sp.get_key_state()
    if state is None or state.key_id != sp.sealer.key.id:
        raise ConfigError("another process changed the encryption key while this one started: start it again")
    rewrap = box.rotate if state.pending else None
    held = await _seal_session_secret(sp)
    for model in stored_secret_models():
        held |= await _seal_rows(sp, model, rewrap)
    if not state.pending:
        return state
    kinds = {kind for model in stored_secret_models() if (kind := kind_for_model(model))}
    await sp.get_event_store().rewrite_payloads(tuple(sorted(kinds | _SECRET_EVENT_KINDS)), redact_payload)
    pending = [p for p in state.pending if p != _PLAIN and p[:8] in held]
    if _PLAIN in state.pending:
        try:
            await sp.drop_old_copies()
        except Exception as exc:  # another process has the file open, the disk is full: never a reason not to start
            logger.warning("replaced values could not be removed from disk, the next start tries again: %s", exc)
            pending = [_PLAIN, *pending]
    done = KeyState(key_id=state.key_id, pending=pending)
    await sp.set_key_state(done)
    return done


async def _seal_session_secret(sp: StorageProvider) -> set[str]:
    """Seal the stored session secret under the key in use; returns the ids of the keys it is under."""
    raw = await sp.raw_session_secret()
    if raw is None:
        return set()
    if key_ids_in(raw) != {sp.sealer.key.id[:8]}:
        try:
            opened = sp.sealer.open_text(*SESSION_SECRET_PLACE, value=raw)
        except SealError as exc:
            logger.error("the stored session secret is left as it is: %s", exc)
            return set(key_ids_in(raw))
        new = sp.sealer.seal_text(*SESSION_SECRET_PLACE, value=opened)
        if await sp.write_raw_session_secret(raw, new):
            raw = new
    return set(key_ids_in(raw))


async def _seal_rows(
    sp: StorageProvider, model: type[Identifiable], rewrap: Callable[[str], str] | None,
) -> set[str]:
    """Seal the rows of ``model``; returns the ids of the keys they are under. A write another process beat is redone.
    """
    table = _table_name_for(model)
    for _ in range(_WRITE_ATTEMPTS):
        held: set[str] = set()
        lost = False
        after = ""
        while rows := await sp.raw_rows(model, after=after):
            after = rows[-1][0]
            for row_id, raw in rows:
                new = _sealed(sp.sealer, model, table, row_id, raw, rewrap)
                if new is not None and not await sp.write_raw(model, row_id, raw, new):
                    lost, new = True, None
                held |= key_ids_in(raw if new is None else new)
        if not lost:
            break
    return held


def _sealed(
    sealer: Sealer,
    model: type[Identifiable],
    table: str,
    row_id: str,
    raw: dict,
    rewrap: Callable[[str], str] | None,
) -> dict | None:
    """``raw`` with its secrets sealed, or ``None`` when there is nothing to write. A row that does not read is left."""
    try:
        doc = sealer.open_row(model, table, row_id, raw)
        row = model.model_validate({**doc, "id": row_id}, context=stored_row_context())
    except SealError as exc:
        logger.error("a stored row is left as it is: %s", exc)
        return None
    except ValidationError:  # its message quotes values, so only the row is named
        logger.error("a stored row is left as it is: %s row %r does not read", model.__name__, row_id)
        return None
    canonical = dump_for_storage(row)
    if rewrap is None and not sealer.left_plain(model, canonical, raw):
        return None
    new = sealer.reseal_row(model, table, row_id, raw, canonical, rewrap=rewrap)
    return None if new == raw else new


def _report(keys: _Keys, state: KeyState) -> None:
    earlier = ", ".join(p for p in state.pending if p != _PLAIN)
    if earlier:
        logger.warning("stored values are still under an earlier key (%s): keep it set until a start finishes", earlier)
    elif keys.old is None:
        return
    elif keys.old_file is not None:
        logger.info(
            "the stored secrets are under the new key: the key file at %s is not needed any more", keys.old_file
        )
    else:
        logger.info("the stored secrets are under the new key: PRIMER_ENCRYPTION_KEY_OLD can be removed")


def _status(config: AppConfig, keys: _Keys, state: KeyState | None) -> EncryptionStatus:
    found = keys.found
    if found is None or state is None:
        return EncryptionStatus(encrypted=False, source=None, path=None, old_key_can_go=False)
    source = found.source
    if source != "variable" and config.encryption_key_file is None:
        source = "made"  # primer's own file, made at this start or an earlier one
    return EncryptionStatus(
        encrypted=True,
        source=source,
        path=None if found.path is None else str(found.path),
        old_key_can_go=keys.old is not None and set(state.pending) <= {_PLAIN},  # rewriting the file needs no key
    )
