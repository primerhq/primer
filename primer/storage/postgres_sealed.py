"""Postgres's raw access for encryption at rest: rows, the key state, the session secret and old event payloads, as
stored. Nothing here seals or opens, and no write here appends an event or moves ``updated_at``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from primer.model.common import Identifiable
from primer.storage.sealing import KeyState

_EVENT_PAGE = 500


def _document(value: Any) -> dict:
    """A ``jsonb`` value as a dict; ``{}`` when it is not an object, which no model accepts."""
    doc = json.loads(value) if isinstance(value, str) else value
    return doc if isinstance(doc, dict) else {}


class PostgresSealedRows:
    """The raw-row half of ``PostgresStorageProvider``; see ``StorageProvider`` for what each method promises.

    ``drop_old_copies`` stays the default: Postgres reclaims old row versions itself.
    """

    async def get_key_state(self) -> KeyState | None:
        sql = f"SELECT encryption FROM {self.system_state_table} WHERE id = 'singleton'"
        async with self.pool.acquire() as conn:
            text = await conn.fetchval(sql)
        return None if text is None else KeyState.model_validate_json(text)

    async def set_key_state(self, state: KeyState | None) -> None:
        text = None if state is None else state.model_dump_json()
        async with self.pool.acquire() as conn:
            await conn.execute(f"UPDATE {self.system_state_table} SET encryption = $1 WHERE id = 'singleton'", text)

    async def raw_session_secret(self) -> str | None:
        sql = f"SELECT session_secret FROM {self.system_state_table} WHERE id = 'singleton'"
        async with self.pool.acquire() as conn:
            return await conn.fetchval(sql)

    async def write_raw_session_secret(self, old: str | None, new: str | None) -> bool:
        sql = (
            f"UPDATE {self.system_state_table} SET session_secret = $1 "
            "WHERE id = 'singleton' AND session_secret IS NOT DISTINCT FROM $2 RETURNING id"
        )
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(sql, new, old) is not None

    async def raw_rows(
        self, model_cls: type[Identifiable], *, after: str = "", limit: int = 200,
    ) -> list[tuple[str, dict]]:
        table = await self._table_of(model_cls)
        sql = f"SELECT id, data FROM {table} WHERE id > $1 ORDER BY id LIMIT $2"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, after, limit)
        return [(row["id"], _document(row["data"])) for row in rows]

    async def write_raw(self, model_cls: type[Identifiable], row_id: str, old: dict, new: dict | None) -> bool:
        table = await self._table_of(model_cls)
        if new is None:
            sql = f"DELETE FROM {table} WHERE id = $1 AND data = $2::jsonb RETURNING id"
            params = (row_id, json.dumps(old))
        else:
            sql = f"UPDATE {table} SET data = $3::jsonb WHERE id = $1 AND data = $2::jsonb RETURNING id"
            params = (row_id, json.dumps(old), json.dumps(new))
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(sql, *params) is not None

    async def _table_of(self, model_cls: type[Identifiable]) -> str:
        handle = self.get_storage(model_cls)
        await handle._ensure_table()  # noqa: SLF001
        return handle._qualified  # noqa: SLF001


class PostgresEventRewrite:
    """``rewrite_payloads`` of ``PostgresEventStore``."""

    async def rewrite_payloads(self, kinds: Sequence[str], rewrite: Callable[[Any], Any]) -> int:
        if not kinds:
            return 0
        await self.ensure_schema()
        sql = (
            f"SELECT id, payload FROM {self._qualified} WHERE id > $1 AND entity_kind = ANY($2::text[]) "
            f"ORDER BY id LIMIT {_EVENT_PAGE}"
        )
        changed = after = 0
        while True:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(sql, after, list(kinds))
                if not rows:
                    return changed
                after = rows[-1]["id"]
                updates = []
                for row in rows:
                    value = row["payload"]
                    old = json.loads(value) if isinstance(value, str) else value
                    new = rewrite(old)
                    if new != old:
                        updates.append((row["id"], json.dumps(new)))
                if updates:
                    await conn.executemany(f"UPDATE {self._qualified} SET payload = $2::jsonb WHERE id = $1", updates)
                    changed += len(updates)
