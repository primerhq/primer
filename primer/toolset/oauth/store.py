"""Typed access to the token, client and pending-sign-in tables of MCP toolset sign-ins; the sealing is done here.

Only ciphertext reaches storage; token rows move by compare-and-set; a pending sign-in is single use and stored under a
hash of its ``state``; a token row is served only to the pair it names. No log or error text carries a row's secrets.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import SecretStr
from pydantic_core import to_jsonable_python

from primer.common.secret_box import SecretBox, is_sealed
from primer.int.storage_provider import StorageProvider
from primer.model.common import dump_for_storage
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.mcp_oauth import McpOAuthClient, McpOAuthPendingSignIn, McpOAuthTokenSet
from primer.model.storage import CursorPage
from primer.storage import raw_generation
from primer.storage.cas import patch_if_checked
from primer.storage.q import Q

__all__ = ["McpOAuthStore", "binding_digest", "forget_sign_in", "forget_user_sign_ins", "pending_key", "token_key"]

logger = logging.getLogger(__name__)

#: Sealed fields. Plaintext in one would put a token in the database, so such a write is refused.
_SEALED_FIELDS = ("access_token_enc", "refresh_token_enc", "client_secret_enc", "code_verifier_enc")

#: Re-reads after losing a connect's compare-and-set; each loss means someone else just wrote the row.
_REPLACE_ATTEMPTS = 8
_PAGE = 100


def _json_ready(value: Any) -> Any:
    """``value`` as the storage patch wants it: a sealed value as ciphertext, a timestamp in the
    model's JSON form (UTC).
    """
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, datetime):
        value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return to_jsonable_python(value)
    return value


def _require_sealed(values: Mapping[str, Any]) -> None:
    """Refuse a write whose secret fields hold anything but a sealed value. The message names the field, never the value."""
    for name in _SEALED_FIELDS:
        value = values.get(name)
        if value is None:
            continue
        text = value.get_secret_value() if isinstance(value, SecretStr) else value
        if not is_sealed(text):
            raise ValueError(f"{name} must hold a sealed value (McpOAuthStore.seal), never plaintext")


def _require_sealed_row(row: Any) -> None:
    _require_sealed({name: getattr(row, name, None) for name in _SEALED_FIELDS})


def pending_key(state: str) -> str:
    """The id a pending sign-in is stored under: the SHA-256 hex of its ``state``. Knowing it does not take the row back; only the state does."""
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def token_key(toolset_id: str, user_id: str) -> str:
    """``u-`` and the SHA-256 of toolset id NUL user id (no id contains NUL), so no pair collides with another or with a
    bare toolset id, the shared row's.
    """
    return "u-" + hashlib.sha256(f"{toolset_id}\0{user_id}".encode()).hexdigest()


def binding_digest(nonce: str) -> str:
    """What a pending sign-in keeps of the browser nonce: its SHA-256, so a reader of the table
    cannot forge the cookie.
    """
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def _bound_to(row: McpOAuthPendingSignIn, nonce: str) -> bool:
    """Whether ``nonce`` is the one ``row`` was started with (compared in constant time). A row with no binding is bound to nothing."""
    return row.browser_binding is not None and hmac.compare_digest(row.browser_binding, binding_digest(nonce))


async def _delete_quietly(storage: Any, row_id: str) -> bool:
    """Delete one row; ``True`` when there was one (deleting nothing is not an error)."""
    try:
        await storage.delete(row_id)
    except NotFoundError:
        return False
    return True


async def _rows_where(storage: Any, model: type, field: str, value: str) -> list[Any]:
    """Every row of ``storage`` whose ``field`` is ``value``, read in full (page by page) before the caller deletes any."""
    predicate = Q(model).where(field, value).build()
    rows: list[Any] = []
    cursor: str | None = None
    while True:
        page = await storage.find(predicate, CursorPage(cursor=cursor, length=_PAGE))
        rows.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return rows


async def _pending_rows(pending: Any, toolset_id: str) -> list[McpOAuthPendingSignIn]:
    """Every pending sign-in of one toolset, live and expired."""
    return await _rows_where(pending, McpOAuthPendingSignIn, "toolset_id", toolset_id)


async def _forget(tokens: Any, clients: Any, pending: Any, toolset_id: str) -> None:
    await _delete_quietly(tokens, toolset_id)          # the shared row, and any written before rows named their toolset
    for row in await _rows_where(tokens, McpOAuthTokenSet, "toolset_id", toolset_id):
        await _delete_quietly(tokens, row.id)
    await _delete_quietly(clients, toolset_id)
    for row in await _pending_rows(pending, toolset_id):
        await _delete_quietly(pending, row.id)


async def forget_sign_in(storage_provider: StorageProvider, toolset_id: str) -> None:
    """Remove everything stored for a toolset's sign-ins, without a key (nothing is sealed or opened).

    Every path that deletes a toolset calls this or :meth:`McpOAuthStore.forget`, so a toolset recreated under the same
    id is never connected on the deleted one's sign-in.
    """
    await _forget(
        storage_provider.get_storage(McpOAuthTokenSet),
        storage_provider.get_storage(McpOAuthClient),
        storage_provider.get_storage(McpOAuthPendingSignIn),
        toolset_id,
    )


async def forget_user_sign_ins(storage_provider: StorageProvider, user_id: str) -> None:
    """Remove one person's token rows and pending sign-ins on every toolset, without a key; shared rows and registered
    clients stay. Removing a user calls it.
    """
    tokens = storage_provider.get_storage(McpOAuthTokenSet)
    pending = storage_provider.get_storage(McpOAuthPendingSignIn)
    for storage, model in ((tokens, McpOAuthTokenSet), (pending, McpOAuthPendingSignIn)):
        for row in await _rows_where(storage, model, "user_id", user_id):
            await _delete_quietly(storage, row.id)


class McpOAuthStore:
    """Sealing plus typed access to the token, client and pending-sign-in tables."""

    def __init__(self, storage_provider: StorageProvider, box: SecretBox) -> None:
        self._box = box
        self._tokens = storage_provider.get_storage(McpOAuthTokenSet)
        self._clients = storage_provider.get_storage(McpOAuthClient)
        self._pending = storage_provider.get_storage(McpOAuthPendingSignIn)

    def seal(self, plaintext: str) -> SecretStr:
        """``plaintext`` as the ciphertext a row stores, held in a ``SecretStr`` so it never prints."""
        return SecretStr(self._box.encrypt(plaintext))

    def unseal(self, sealed: SecretStr | None) -> str | None:
        """The plaintext of a sealed value (``None`` for ``None``); ``SecretBoxError`` when it cannot be opened."""
        if sealed is None:
            return None
        return self._box.decrypt(sealed.get_secret_value())

    async def get_tokens(self, key: str, *, toolset_id: str | None = None, user_id: str | None = None) -> McpOAuthTokenSet | None:
        """The token row under ``key`` only if it names the pair read for: ``toolset_id`` (default ``key``, the shared
        row) and ``user_id`` (``None``: the shared row); else ``None``.
        """
        row = await self._tokens.get(key)
        if row is None or row.toolset_id != (toolset_id or key) or row.user_id != user_id:
            return None
        return row

    async def replace_tokens(self, row: McpOAuthTokenSet) -> McpOAuthTokenSet:
        """Store ``row``, replacing any stored row with ``version = stored.version + 1`` (a connect
        also drops a held lease).

        The bumped version tells a refresh in flight that its row changed; the write is a compare-and-set on the version
        read, so two connects never write one version twice.
        """
        _require_sealed_row(row)
        for _ in range(_REPLACE_ATTEMPTS):
            stored = await self._tokens.get(row.id)
            if stored is None:
                try:
                    return await self._tokens.create(row)
                except ConflictError:
                    continue
            bumped = row.model_copy(update={"version": stored.version + 1})
            document = {key: value for key, value in dump_for_storage(bumped).items() if key != "id"}
            try:
                replaced = await patch_if_checked(self._tokens, row.id, document, where={"version": [raw_generation(stored, "version")]})
            except NotFoundError:
                continue                                # deleted between the read and the write: create it
            if replaced is not None:
                return replaced
        raise ConflictError(f"the sign-in of MCP toolset {row.toolset_id or row.id} was changed by other writers {_REPLACE_ATTEMPTS} times in a row")

    async def patch_tokens(self, key: str, patch: Mapping[str, Any], *, where: Mapping[str, Sequence[Any]]) -> McpOAuthTokenSet | None:
        """Write only the named fields, iff every ``where`` clause matches the CURRENT document.

        A ``SecretStr`` is written as ciphertext, a ``datetime`` as the model's ISO form. ``where`` values come from
        :func:`primer.storage.raw_generation` of the row read, never re-formatted. ``None`` when not applied: the guard
        lost or the row is gone (read again to tell which).
        """
        _require_sealed(patch)
        document = {key: _json_ready(value) for key, value in patch.items()}
        guard = {key: [_json_ready(value) for value in allowed] for key, allowed in where.items()}
        try:
            return await patch_if_checked(self._tokens, key, document, where=guard)
        except NotFoundError:
            return None

    async def delete_tokens(self, key: str) -> bool:
        """Remove the token row stored under ``key``. ``True`` when there was one; deleting nothing is not an error."""
        return await _delete_quietly(self._tokens, key)

    async def get_client(self, toolset_id: str) -> McpOAuthClient | None:
        return await self._clients.get(toolset_id)

    async def put_client(self, row: McpOAuthClient) -> McpOAuthClient:
        """Store the toolset's registered client, replacing a previous registration."""
        _require_sealed_row(row)
        for _ in range(_REPLACE_ATTEMPTS):
            try:
                return await self._clients.create(row)
            except ConflictError:
                pass
            try:
                return await self._clients.update(row)
            except NotFoundError:                       # deleted in between: the registration is simply new
                continue
        raise ConflictError(f"the registered client of MCP toolset {row.id} was changed by other writers {_REPLACE_ATTEMPTS} times in a row")

    async def put_pending(self, row: McpOAuthPendingSignIn) -> None:
        """Store a started sign-in. ``row.id`` is its ``state``; the row is stored under :func:`pending_key` of it, so the state is never a row id."""
        _require_sealed_row(row)
        await self._pending.create(row.model_copy(update={"id": pending_key(row.id)}))

    async def take_pending(self, state: str, *, now: datetime, browser_binding: str | None = None) -> McpOAuthPendingSignIn | None:
        """Claim the pending sign-in for ``state``, once: ``None`` when unknown, claimed or expired (an
        expired row is deleted).

        The claim is a compare-and-set on ``consumed``, so concurrent callers (two pods, a replay) get it exactly once;
        the row returned carries :func:`pending_key` as its id, never the state. With ``browser_binding``, only the
        browser that started the sign-in can claim it, and another leaves the row as it was.
        """
        key = pending_key(state)
        row = await self._pending.get(key)
        if row is None or row.consumed:
            return None
        if row.expires_at <= now:
            await self._drop_pending(key)
            return None
        if browser_binding is not None and not _bound_to(row, browser_binding):
            return None
        try:
            claimed = await patch_if_checked(self._pending, key, {"consumed": True}, where={"consumed": [False]})
        except NotFoundError:
            return None                                 # another caller claimed it AND deleted it between our read and our claim
        if claimed is None:
            return None
        await self._drop_pending(key)
        return claimed

    async def purge_pending(self, toolset_id: str, *, now: datetime) -> int:
        """Delete the toolset's expired pending sign-ins; the number deleted. Live ones are left alone."""
        removed = 0
        for row in await self._pending_of(toolset_id):
            if row.expires_at <= now and await self._drop_pending(row.id):
                removed += 1
        return removed

    async def drop_pending(self, toolset_id: str, user_id: str | None) -> int:
        """Delete the toolset's pending sign-ins of one person (``None``: the system person), live ones too: after a
        disconnect, a sign-in started before it must not reconnect them.
        """
        removed = 0
        for row in await self._pending_of(toolset_id):
            if row.user_id == user_id and await self._drop_pending(row.id):
                removed += 1
        return removed

    async def forget(self, toolset_id: str) -> None:
        """Remove everything stored for the toolset, live pending sign-ins included (:func:`forget_sign_in`)."""
        await _forget(self._tokens, self._clients, self._pending, toolset_id)

    async def _pending_of(self, toolset_id: str) -> list[McpOAuthPendingSignIn]:
        return await _pending_rows(self._pending, toolset_id)

    async def _drop_pending(self, key: str) -> bool:
        return await _delete_quietly(self._pending, key)
