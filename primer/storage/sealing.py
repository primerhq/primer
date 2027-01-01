"""The sealed form of a stored secret, and the walk that seals and opens the secrets of one row.

A sealed value is ``v2.<first 8 hex of the key id>.<base64url of nonce and ciphertext>``: AES-256-GCM, bound to its
table, row and field path. Only the fields :func:`secret_fields_of` names are walked; other models pass through.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import re
from collections.abc import Callable, Iterator
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel

from primer.common.url_userinfo import mask_userinfo
from primer.model.common import StoredSecret
from primer.model.except_ import RowDecodeError, ValidationError
from primer.storage.secret_fields import secret_fields_of

__all__ = [
    "SESSION_SECRET_PLACE",
    "KeyState",
    "SealError",
    "SecretKey",
    "Sealer",
    "is_sealed_text",
    "key_ids_in",
    "open_stored_row",
    "open_stored_session_secret",
]

#: The place the session secret of ``system_state`` is sealed for (:meth:`Sealer.seal_text`).
SESSION_SECRET_PLACE = ("system_state", "singleton", "session_secret")

_KEY_INFO = b"primer/stored-secrets/v2"
_ID_INFO = b"primer/stored-secrets/key-id"
_NONCE_BYTES = 12
# The shortest sealed text holds an empty value: a 12 byte nonce and a 16 byte tag are 38 base64url characters.
_SEALED = re.compile(r"v2\.([0-9a-f]{8})\.([A-Za-z0-9_-]{38,})")
_LOOKS_SEALED = "this looks like a value primer has encrypted: enter the secret itself"


class SealError(Exception):
    """A stored secret cannot be opened. The message names the model, the row and the field, never a value."""


def _derive(text: str, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=None, info=info).derive(text.encode("utf-8"))


@dataclasses.dataclass(frozen=True)
class SecretKey:
    """One encryption key, derived from its text. ``repr`` shows the id only."""

    id: str
    aead: AESGCM = dataclasses.field(repr=False, compare=False)

    @classmethod
    def from_text(cls, text: str) -> SecretKey:
        if not text:
            raise ValueError("key material must not be empty")
        return cls(id=_derive(text, _ID_INFO, 8).hex(), aead=AESGCM(_derive(text, _KEY_INFO, 32)))


class KeyState(BaseModel):
    """What the database records about its encryption: the id of the key in use, and what is still to be rewritten
    (``"plain"``, or the id of an earlier key).
    """

    key_id: str
    pending: list[str] = []


def is_sealed_text(value: Any) -> bool:
    """Whether ``value`` has the sealed form (not proof that it opens)."""
    return isinstance(value, str) and _SEALED.fullmatch(value) is not None


def key_ids_in(doc: Any) -> frozenset[str]:
    """The 8 hex key ids of every sealed text anywhere in ``doc``."""
    return frozenset(found[1] for _, text in _leaves(doc, ()) if (found := _SEALED.fullmatch(text)))


def _key(key: Any) -> str:
    """A dict key as JSON writes it, so the place is the same when the row is read back."""
    return key if isinstance(key, str) else json.dumps(key)


def _leaves(value: Any, path: tuple) -> Iterator[tuple[tuple, str]]:
    """``(path, text)`` for every text in ``value``; a list position is a number."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, sub in value.items():
            yield from _leaves(sub, (*path, _key(key)))
    elif isinstance(value, (list, tuple)):
        for index, sub in enumerate(value):
            yield from _leaves(sub, (*path, index))


def _walk(value: Any, path: tuple, leaf: Callable[[str, tuple], str]) -> Any:
    """A copy of ``value`` with ``leaf(text, path)`` in place of every text."""
    if isinstance(value, str):
        return leaf(value, path)
    if isinstance(value, dict):
        return {key: _walk(sub, (*path, _key(key)), leaf) for key, sub in value.items()}
    if isinstance(value, (list, tuple)):
        return [_walk(sub, (*path, index), leaf) for index, sub in enumerate(value)]
    return value


def _at(doc: Any, path: tuple) -> Any:
    """What ``path`` names in ``doc``, or ``None``."""
    for part in path:
        if isinstance(doc, dict):
            doc = doc.get(part)
        elif isinstance(doc, list) and isinstance(part, int) and part < len(doc):
            doc = doc[part]
        else:
            return None
    return doc


def _replaced(doc: Any, path: tuple, value: Any) -> Any:
    """A copy of ``doc`` with ``value`` at ``path``, which it must hold."""
    if not path:
        return value
    head, rest = path[0], path[1:]
    if isinstance(doc, list):
        return [_replaced(sub, rest, value) if index == head else sub for index, sub in enumerate(doc)]
    return {**doc, head: _replaced(doc[head], rest, value)}


def _is_secret(text: str) -> bool:
    """A leaf to seal: a value the storage dump marked, or a URL with a password."""
    return isinstance(text, StoredSecret) or mask_userinfo(text) != text


def _aad(place: tuple) -> bytes:
    return json.dumps(list(place)).encode("utf-8")


def _field(place: tuple) -> str:
    """The field path of a ``(table, row id, *path)`` place, dotted."""
    return ".".join(str(part) for part in place[2:])


@dataclasses.dataclass(frozen=True)
class Sealer:
    """Seals with ``key`` and opens with ``key`` or ``old``. Without a key it seals and opens nothing, and only refuses
    a text that looks sealed.
    """

    key: SecretKey | None = None
    old: SecretKey | None = dataclasses.field(default=None, kw_only=True)

    def seal_row(self, model_cls: Any, table: str, row_id: str, doc: dict) -> dict:
        """``doc`` (a storage dump without its id) with its secrets sealed."""
        names = secret_fields_of(model_cls)
        if not names:
            return doc
        return {
            name: _walk(value, (table, row_id, name), self._seal_leaf) if name in names else value
            for name, value in doc.items()
        }

    def seal_patch(
        self, model_cls: Any, table: str, row_id: str, patch: dict, paths: dict[tuple[str, ...], Any],
    ) -> tuple[dict, dict]:
        """``patch_if``'s ``patch`` and ``set_paths``, each value sealed for the place it is written to."""
        names = secret_fields_of(model_cls)
        if not names:
            return patch, paths
        sealed_patch = {
            name: _walk(value, (table, row_id, name), self._seal_leaf) if name in names else value
            for name, value in patch.items()
        }
        sealed_paths = {
            path: _walk(value, (table, row_id, *path), self._seal_leaf) if path[0] in names else value
            for path, value in paths.items()
        }
        return sealed_patch, sealed_paths

    def open_row(self, model_cls: Any, table: str, row_id: str, doc: dict) -> dict:
        """``doc`` with every sealed text of its secret fields opened; :class:`SealError` when one does not open."""
        names = secret_fields_of(model_cls)
        if not names:
            return doc

        def leaf(text: str, place: tuple) -> str:
            return self._open(text, place, model_cls.__name__)

        return {
            name: _walk(value, (table, row_id, name), leaf) if name in names else value
            for name, value in doc.items()
        }

    def open_or_blank(
        self, model_cls: Any, table: str, row_id: str, doc: dict, blank: Callable[[tuple], str],
    ) -> tuple[dict, list[str]]:
        """:meth:`open_row` with ``blank(place)`` for each sealed text that does not open, and those fields' names."""
        lost: list[str] = []

        def leaf(text: str, place: tuple) -> str:
            try:
                return self._open(text, place, model_cls.__name__)
            except SealError:
                lost.append(_field(place))
                return blank(place)

        names = secret_fields_of(model_cls)
        opened = {
            name: _walk(value, (table, row_id, name), leaf) if name in names else value
            for name, value in doc.items()
        }
        return opened, lost

    def left_plain(self, model_cls: Any, canonical: dict, raw: dict) -> frozenset[str]:
        """The secret fields where ``raw`` holds a secret of ``canonical`` unsealed, elsewhere or under another key."""
        if self.key is None:
            return frozenset()
        return frozenset(
            path[0] for path, _ in self._secrets(model_cls, canonical) if not self._is_mine(_at(raw, path))
        )

    def reseal_row(
        self,
        model_cls: Any,
        table: str,
        row_id: str,
        raw: dict,
        canonical: dict,
        *,
        rewrap: Callable[[str], str] | None = None,
    ) -> dict:
        """``raw`` with only its secrets changed: all sealed with ``key``, ``rewrap`` applied to each opened value. If
        ``raw`` holds one of ``canonical``'s secrets somewhere else, the whole ``canonical`` sealed.
        """
        if self.key is None:
            return raw
        again = rewrap or (lambda text: text)
        secrets = list(self._secrets(model_cls, canonical))
        if any(not isinstance(_at(raw, path), str) for path, _ in secrets):
            whole = {name: value for name, value in canonical.items() if name != "id"}
            for path, value in secrets:
                whole = _replaced(whole, path, StoredSecret(again(value)))
            return self.seal_row(model_cls, table, row_id, whole)
        out = raw
        for path, _ in secrets:
            place = (table, row_id, *path)
            stored = _at(raw, path)
            opened = self._open(stored, place, model_cls.__name__)
            value = again(opened)
            if value != opened or not self._is_mine(stored):
                out = _replaced(out, path, self._encrypt(value, place))
        return out

    def seal_text(self, *place: str, value: str) -> str:
        """One value bound to ``place`` (table, row id, field); as it is without a key."""
        return value if self.key is None else self._encrypt(value, place)

    def open_text(self, *place: str, value: str) -> str:
        """The value :meth:`seal_text` sealed for ``place``; any text of another form as it is."""
        return self._open(value, place, place[0])

    def _secrets(self, model_cls: Any, canonical: dict) -> Iterator[tuple[tuple, str]]:
        for name in secret_fields_of(model_cls):
            if name in canonical:
                yield from (leaf for leaf in _leaves(canonical[name], (name,)) if _is_secret(leaf[1]))

    def _is_mine(self, stored: Any) -> bool:
        found = _SEALED.fullmatch(stored) if isinstance(stored, str) else None
        return found is not None and self.key is not None and self.key.id.startswith(found[1])

    def _seal_leaf(self, text: str, place: tuple) -> str:
        if is_sealed_text(text):
            raise ValidationError(f"{_field(place)}: {_LOOKS_SEALED}")
        if self.key is None or not _is_secret(text):
            return text
        return self._encrypt(text, place)

    def _encrypt(self, text: str, place: tuple) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        # surrogatepass: whatever text the row could hold before, it can hold sealed.
        blob = nonce + self.key.aead.encrypt(nonce, text.encode("utf-8", "surrogatepass"), _aad(place))
        return f"v2.{self.key.id[:8]}.{base64.urlsafe_b64encode(blob).rstrip(b'=').decode('ascii')}"

    def _open(self, text: str, place: tuple, model: str) -> str:
        found = _SEALED.fullmatch(text)
        if found is None:
            return text
        where = f"{model} row {place[1]!r}, field {_field(place)}"
        key = next((k for k in (self.key, self.old) if k is not None and k.id.startswith(found[1])), None)
        if key is None:
            raise SealError(f"{where}: sealed with a key that is not loaded")
        try:
            blob = base64.urlsafe_b64decode(found[2] + "=" * (-len(found[2]) % 4))
            opened = key.aead.decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], _aad(place))
        except (InvalidTag, ValueError):
            raise SealError(f"{where}: does not open here (copied from another place, or damaged)") from None
        return opened.decode("utf-8", "surrogatepass")


def open_stored_row(sealer: Sealer, model_cls: Any, table: str, row_id: str, doc: dict) -> dict:
    """:meth:`Sealer.open_row` for a backend: a secret that does not open is the stored data's fault."""
    try:
        return sealer.open_row(model_cls, table, row_id, doc)
    except SealError as exc:
        raise RowDecodeError(
            f"a secret of {model_cls.__name__} row {row_id!r} cannot be opened with the encryption key in use",
            cause=exc,
        ) from exc


def open_stored_session_secret(sealer: Sealer, value: str | None) -> str | None:
    """The stored session secret, opened; ``None`` when there is none."""
    if value is None:
        return None
    try:
        return sealer.open_text(*SESSION_SECRET_PLACE, value=value)
    except SealError as exc:
        raise RowDecodeError(
            "the stored session secret cannot be opened with the encryption key in use", cause=exc,
        ) from exc
