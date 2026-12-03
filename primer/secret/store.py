"""Store-backed :class:`SecretProvider`: the Secret table first, then the process env (design 2026-12-03, section 2.3).

A name resolves to the ``Secret`` row whose ``name`` matches (the install holds at most one row per
name; the write surfaces enforce it). The row's sealed value is opened with the app's
:class:`~primer.common.secret_box.SecretBox` and returned only when ``identity`` holds at least
``read`` on the row (:func:`~primer.access.policy.level_of`) or, with no identity at all, the row is
public. A row that exists but the identity may not use answers ``None`` and does NOT fall through to
the env: an env var of the same name must not paper over a store refusal. Only when the store holds
no row for the name does the process env under the default ``PRIMER_SECRET_`` prefix resolve it, so
operator-set variables keep working. Each successful store resolution moves the row's
``last_used_at``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from pydantic import SecretStr

from primer.access.policy import level_of
from primer.common.secret_box import SecretBox
from primer.int.secret_provider import SecretProvider
from primer.model.secret import Secret
from primer.model.storage import FieldRef, Op, Predicate, Value
from primer.secret.env import EnvSecretProvider

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.int.storage_provider import StorageProvider


class StoreSecretProvider(SecretProvider):
    """Resolve named secrets from the Secret table, then the process env."""

    def __init__(self, storage_provider: "StorageProvider", box: SecretBox) -> None:
        self._secrets = storage_provider.get_storage(Secret)
        self._box = box
        self._env = EnvSecretProvider()

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(
        self, name: str, *, identity: "Person | None" = None
    ) -> SecretStr | None:
        row = await self._row_by_name(name)
        if row is not None:
            if self._may_use(row, identity):
                await self._stamp_last_used(row)
                return SecretStr(self._box.decrypt(row.value.get_secret_value()))
            return None
        return await self._env.get_secret(name)

    async def _row_by_name(self, name: str) -> Secret | None:
        ids = await self._secrets.find_ids(
            Predicate(left=FieldRef(name="name"), op=Op.EQ, right=Value(value=name))
        )
        if not ids:
            return None
        return await self._secrets.get(ids[0][0])

    @staticmethod
    def _may_use(row: Secret, identity: "Person | None") -> bool:
        if identity is None:
            return row.access.public
        return level_of(identity, row.access) is not None

    async def _stamp_last_used(self, row: Secret) -> None:
        # Compare-and-set on the name (immutable in practice, and patch_if
        # requires a guard): a row rewritten in the same instant keeps its
        # own last_used rather than losing it under the stamp.
        await self._secrets.patch_if(
            row.id,
            {"last_used_at": datetime.now(timezone.utc).isoformat()},
            where={"name": [row.name]},
        )
