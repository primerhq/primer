"""Store-backed :class:`SecretProvider`: the Secret table first, then the ``PRIMER_SECRET_`` environment.

A row is returned only to an identity with ``read`` on it (with no identity, only a public row), and a refused row does
NOT fall through to the environment, which is used only when no row has the name. A store read moves ``last_used_at``.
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
        # A guarded write, so a row rewritten in the same instant keeps its own ``last_used_at``.
        await self._secrets.patch_if(
            row.id,
            {"last_used_at": datetime.now(timezone.utc).isoformat()},
            where={"name": [row.name]},
        )
