"""``primer encryption``: give primer a key for the stored secrets, drop what no key opens, or write them plain again.

Each command first says what it found, never a key. ``forget`` and ``off`` read and write rows as they are stored,
under ``migration_lock``, and deal with the session secret before anything tries to read it.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import secrets
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, NamedTuple

import typer
from pydantic import ValidationError

from primer.api.app import _build_storage_provider
from primer.api.config import AppConfig
from primer.common.secret_box import SecretBox, SecretBoxError, is_sealed
from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable, dump_for_storage, stored_row_context
from primer.model.except_ import ConfigError, PrimerError
from primer.model.mcp_oauth import McpOAuthClient, McpOAuthPendingSignIn, McpOAuthTokenSet
from primer.model.scheduler import RuntimeMode
from primer.model.secret import Secret
from primer.secret.at_rest import find_old_key, key_of, stored_secret_models
from primer.secret.checks import ENTER_AGAIN
from primer.secret.encryption_key import FoundKey, find_key, key_file_for, make_key_file
from primer.storage.sealing import SESSION_SECRET_PLACE, KeyState, SealError, Sealer, SecretKey, key_ids_in
from primer.storage.sqlite import SqliteStorageProvider, _table_name_for

__all__ = ["encryption_app"]

encryption_app = typer.Typer(add_completion=False, no_args_is_help=True, help="Encryption of the stored secrets.")

#: Removed rather than emptied: an empty value would be sent silently, a missing one is an error with a name. Only
#: these also hold values primer sealed itself (``v1.``).
_REMOVED: tuple[type[Identifiable], ...] = (Secret, McpOAuthClient, McpOAuthPendingSignIn, McpOAuthTokenSet)
_EMPTY_URL = "https://re-enter.invalid/"
#: Where "" would not do, in an older primer either: a reference to a secret that is not there, which fails when it is
#: used. Random, so that nobody can have made that secret before.
_ENTER_AGAIN = "${secret:" + ENTER_AGAIN + secrets.token_hex(8) + "}"
#: A channel token's rule refuses "", and no webhook signature may be checked against it.
_NEVER_EMPTY = ("app_token", "bot_token", "hmac_secret")
_WRITE_ATTEMPTS = 3
_RESTART = "Restart primer to encrypt what is stored. Keep a copy of the key outside this machine."
_BEATEN = "rows changed while this ran: stop every primer process and run it again"

_ConfigFile = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="Path to a YAML config file, as for `primer api`.", dir_okay=False),
]
_Yes = Annotated[bool, typer.Option("--yes", help="Do not ask first.")]


class _Keys(NamedTuple):
    """What can be opened: with the key found, the old one and the session secret."""

    key: SecretKey | None
    old: SecretKey | None
    materials: tuple[str, ...]  # what can open the values primer sealed itself (``v1.``)
    raw_session: str | None  # the session secret as stored
    session: str | None  # and opened; ``None`` when there is none or it does not open

    @property
    def box(self) -> SecretBox | None:
        return SecretBox.from_key_material(*self.materials) if self.materials else None

    @property
    def session_lost(self) -> bool:
        return self.raw_session is not None and self.session is None


class _Row(NamedTuple):
    """A row with a secret that does not open: what is said about it, and what ``forget`` writes."""

    label: str
    outcome: str
    new: dict | None  # ``None`` removes the row
    left: bool = False


@encryption_app.command("on")
def turn_on(
    config: _ConfigFile = None,
    print_key: Annotated[
        bool, typer.Option("--print", help="Print a new key for PRIMER_ENCRYPTION_KEY and write no key."),
    ] = False,
) -> None:
    """Give primer a key, so that it encrypts the stored secrets at its next start."""
    _run(config, functools.partial(_turn_on, print_key=print_key))


@encryption_app.command("forget")
def forget(config: _ConfigFile = None, yes: _Yes = False) -> None:
    """When a key is lost: empty or remove every stored secret that no key opens."""
    _run(config, functools.partial(_forget, yes=yes))


@encryption_app.command("off")
def turn_off(config: _ConfigFile = None, yes: _Yes = False) -> None:
    """Write every stored secret plain again, so that an older version of primer can read the database."""
    _run(config, functools.partial(_turn_off, yes=yes))


def _run(config_file: Path | None, command: Callable[[AppConfig, StorageProvider], Awaitable[None]]) -> None:
    """``command`` on the configured database, under ``migration_lock`` so that no starting primer changes keys."""
    from primer.cli import _load_config  # primer.cli mounts this module

    config = _load_config(config_file, RuntimeMode.API)

    async def _locked() -> None:
        sp = _build_storage_provider(config)
        await sp.initialize()
        try:
            async with sp.migration_lock():
                await command(config, sp)
        finally:
            await sp.aclose()

    try:
        asyncio.run(_locked())
    except (PrimerError, SealError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _source(found: FoundKey) -> str:
    return "PRIMER_ENCRYPTION_KEY" if found.source == "variable" else str(found.path)


def _say_found(state: KeyState | None, found: FoundKey | None, *, err: bool = False) -> None:
    encrypted = "not encrypted" if state is None else f"encrypted with key {state.key_id}"
    key = "no key was found"
    if found is not None:
        key = f"the key from {_source(found)} has the id {SecretKey.from_text(found.text).id}"
    typer.echo(f"Stored secrets are {encrypted}; {key}.", err=err)


async def _turn_on(config: AppConfig, sp: StorageProvider, *, print_key: bool) -> None:
    state = await sp.get_key_state()
    found = find_key(config)
    _say_found(state, found, err=print_key)  # with --print, standard output holds the key and nothing else
    if found is not None:
        if print_key:
            raise ConfigError("a key is already set, so no new one is printed")
        if state is None:
            typer.echo(_RESTART)
        return
    if state is not None:
        raise ConfigError(f"this database needs the key {state.key_id}: give it, or run `primer encryption forget`")
    if print_key:
        typer.echo(secrets.token_hex(32))
        typer.echo(f"Set it as PRIMER_ENCRYPTION_KEY for every primer process. {_RESTART}", err=True)
        return
    path = key_file_for(config)
    if path is None:
        raise ConfigError("an in-memory database is not kept, so it gets no key")
    typer.echo(f"Made a key in {make_key_file(path).path}. {_RESTART}")


async def _keys(config: AppConfig, sp: StorageProvider, state: KeyState, found: FoundKey | None) -> _Keys:
    key = old_text = None
    if found is not None:
        key = key_of(found)
        old_text = find_old_key(config, state, found, key)[0]
    elif config.encryption_key_old is not None:
        old_text = config.encryption_key_old.get_secret_value()
    old = SecretKey.from_text(old_text) if old_text else None
    raw = await sp.raw_session_secret()
    session = None
    if raw is not None:
        with contextlib.suppress(SealError):
            session = Sealer(key, old=old).open_text(*SESSION_SECRET_PLACE, value=raw)
    materials = tuple(text for text in (found and found.text, old_text, config.auth.session_secret, session) if text)
    return _Keys(key, old, materials, raw, session)


def _blank(place: tuple) -> str:
    """What a value that cannot be opened becomes: one its field still accepts."""
    name = next((part for part in reversed(place[2:]) if isinstance(part, str)), "")
    if name in _NEVER_EMPTY:
        return _ENTER_AGAIN
    return _EMPTY_URL if name.lower().endswith("url") else ""


def _box_opens(box: SecretBox | None, value: object) -> bool:
    """``False`` for a value primer sealed itself (``v1.``) that none of the keys opens."""
    if not isinstance(value, str) or not is_sealed(value):
        return True
    if box is None:
        return False
    try:
        box.decrypt(value)
    except SecretBoxError:
        return False
    return True


def _lost_row(
    sealer: Sealer, box: SecretBox | None, model: type[Identifiable], row_id: str, raw: dict,
) -> _Row | None:
    """What to do with a row, or ``None`` when every secret of it opens."""
    table = _table_name_for(model)
    label = f"{model.__name__} {str(raw.get('name') or row_id)!r}"
    doc, fields = sealer.open_or_blank(model, table, row_id, raw, _blank)
    if model in _REMOVED:
        # What primer sealed itself lies in a top-level field of these.
        opens = not fields and all(_box_opens(box, value) for value in doc.values())
        return None if opens else _Row(label, "removed", None)
    if not fields:
        return None
    names = ", ".join(fields)
    try:
        row = model.model_validate({**doc, "id": row_id}, context=stored_row_context())
    except ValidationError:  # its message quotes values, so only the row is named
        return _Row(label, f"{names} cannot be emptied, left as it is", raw, left=True)
    stored = {name: value for name, value in dump_for_storage(row).items() if name != "id"}
    return _Row(label, f"{names} will be emptied", sealer.seal_row(model, table, row_id, stored))


async def _sweep_model(
    sp: StorageProvider, sealer: Sealer, box: SecretBox | None, model: type[Identifiable], *, write: bool,
) -> tuple[list[_Row], set[str], bool]:
    lost: list[_Row] = []
    ids: set[str] = set()
    beaten, after = False, ""
    while page := await sp.raw_rows(model, after=after):
        after = page[-1][0]
        for row_id, raw in page:
            row = _lost_row(sealer, box, model, row_id, raw)
            new = raw if row is None else row.new
            if row is not None:
                lost.append(row)
                if write and new != raw and not await sp.write_raw(model, row_id, raw, new):
                    beaten, new = True, raw
            ids |= key_ids_in(new)
    return lost, ids, beaten


async def _sweep(
    sp: StorageProvider, sealer: Sealer, box: SecretBox | None, *, write: bool,
) -> tuple[list[_Row], set[str], bool]:
    """Every row holding a secret that does not open, the key ids then in use, and whether another process kept
    changing rows. ``write`` stores what each such row says.
    """
    lost: list[_Row] = []
    ids: set[str] = set()
    beaten = False
    for model in stored_secret_models():
        for _ in range(_WRITE_ATTEMPTS):
            rows, under, failed = await _sweep_model(sp, sealer, box, model, write=write)
            if not failed:
                break
        lost += rows
        ids |= under
        beaten |= failed
    return lost, ids, beaten


def _is_terminal() -> bool:
    return sys.stdin.isatty()


def _confirm(yes: bool) -> None:
    """Return to go ahead; on "no", or with nobody to ask, refuse while nothing is changed yet."""
    if yes:
        return
    if not _is_terminal():
        raise ConfigError("there is no terminal to ask on, so nothing was changed: --yes answers for you")
    if not typer.confirm("Go ahead?"):
        raise ConfigError("nothing was changed")


async def _forget(config: AppConfig, sp: StorageProvider, *, yes: bool) -> None:
    state = await sp.get_key_state()
    found = find_key(config)
    _say_found(state, found)
    if state is None:
        raise ConfigError("nothing to forget: the stored secrets are not encrypted")
    keys = await _keys(config, sp, state, found)
    lost, _, _ = await _sweep(sp, Sealer(keys.key, old=keys.old), keys.box, write=False)
    needed = {state.key_id, *state.pending} - {"plain"}
    if not lost and not keys.session_lost and needed <= {k.id for k in (keys.key, keys.old) if k is not None}:
        raise ConfigError("nothing to forget: the keys given open everything")
    path = key_file_for(config) if found is None else None  # a recorded state means the database is a kept one
    typer.echo("Stop every primer process first. What cannot be read is lost for good.")
    for row in lost:
        typer.echo(f"  {row.label}: {row.outcome}")
    if keys.session_lost:
        again = "" if config.auth.session_secret else ", so everyone signs in again"
        typer.echo(f"  the session secret: dropped{again}")
    if path is not None:
        typer.echo(f"  a new key is made in {path}")
    _confirm(yes)
    if keys.session_lost and not await sp.write_raw_session_secret(keys.raw_session, None):
        raise ConfigError(_BEATEN)
    await _write_forgotten(sp, keys, found or make_key_file(path))
    if any(row.left for row in lost):
        raise ConfigError("the rows named as left could not be emptied")


async def _write_forgotten(sp: StorageProvider, keys: _Keys, found: FoundKey) -> None:
    """The rows first and the state last, so that a run killed halfway can be run again."""
    key, old = key_of(found), keys.old
    _, ids, beaten = await _sweep(sp, Sealer(key, old=old), keys.box, write=True)
    if beaten:
        raise ConfigError(_BEATEN)
    if keys.session is not None:
        ids |= key_ids_in(keys.raw_session)
    # What still is under the old key is sealed again by the next start, which needs that key for it.
    still_old = old is not None and old.id != key.id and old.id[:8] in ids
    await sp.set_key_state(KeyState(key_id=key.id, pending=["plain", old.id] if still_old else ["plain"]))
    typer.echo(f"Done. Restart primer with the key from {_source(found)}, then enter again what was emptied.")
    if still_old:
        typer.echo("Keep the old key set until that start has finished.")


async def _turn_off(config: AppConfig, sp: StorageProvider, *, yes: bool) -> None:
    state = await sp.get_key_state()
    found = find_key(config)
    _say_found(state, found)
    if state is None:
        typer.echo("Nothing to turn off: the stored secrets are not encrypted.")
        return
    keys = await _keys(config, sp, state, found)
    lost, _, _ = await _sweep(sp, Sealer(keys.key, old=keys.old), keys.box, write=False)
    if lost or keys.session_lost:
        for label in [row.label for row in lost] + ["the session secret"] * keys.session_lost:
            typer.echo(f"  {label}: does not open")
        raise ConfigError("nothing was changed: give the key for these, or run `primer encryption forget` first")
    typer.echo("Stop every primer process first. Every stored secret is written plain into the database.")
    _confirm(yes)
    await _write_plain(config, sp, keys, found, state)
    typer.echo("Turned off. Start an older primer with the same PRIMER_ENCRYPTION_KEY and session secret as here.")
    when = "even when it finds no key" if isinstance(sp, SqliteStorageProvider) else "if it finds a key"
    typer.echo(f"This version of primer encrypts them again at its next start, {when}.")


async def _write_plain(
    config: AppConfig, sp: StorageProvider, keys: _Keys, found: FoundKey | None, state: KeyState,
) -> None:
    """The state goes last: killed halfway, this version still opens the database, and its next start encrypts all
    of it again and removes the plain copies from disk.
    """
    await sp.set_key_state(KeyState(key_id=state.key_id, pending=sorted({"plain", *state.pending})))
    session = keys.session
    if session is None and not config.auth.session_secret:
        session = secrets.token_hex(32)
    # Before the rows: they may be sealed under it.
    if session != keys.raw_session and not await sp.write_raw_session_secret(keys.raw_session, session):
        raise ConfigError(_BEATEN)
    # An older primer opens what it sealed itself with PRIMER_ENCRYPTION_KEY, else with the session secret.
    theirs = found.text if found is not None and found.source == "variable" else config.auth.session_secret or session
    rotate = SecretBox.from_key_material(theirs, *keys.materials).rotate
    sealer = Sealer(keys.key, old=keys.old)
    for model in stored_secret_models():
        for _ in range(_WRITE_ATTEMPTS):
            if await _open_model(sp, sealer, model, rotate if model in _REMOVED else None):
                break
        else:
            raise ConfigError(_BEATEN)
    await sp.set_key_state(None)


async def _open_model(
    sp: StorageProvider, sealer: Sealer, model: type[Identifiable], rotate: Callable[[str], str] | None,
) -> bool:
    """Write every row of ``model`` opened; ``False`` when another process changed one meanwhile."""
    table, after, done = _table_name_for(model), "", True
    while page := await sp.raw_rows(model, after=after):
        after = page[-1][0]
        for row_id, raw in page:
            doc = sealer.open_row(model, table, row_id, raw)
            if rotate is not None:  # these keep what primer sealed itself in top-level fields
                doc = {name: rotate(value) if isinstance(value, str) else value for name, value in doc.items()}
            if doc != raw and not await sp.write_raw(model, row_id, raw, doc):
                done = False
    return done
