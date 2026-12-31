"""SQLite's raw access for encryption at rest: rows, the key state, the session secret and old event payloads, as
stored. Nothing here seals or opens, and no write here appends an event or moves ``updated_at``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from typing import Any

from primer.model.common import Identifiable
from primer.model.except_ import ProviderError
from primer.storage.sealing import KeyState

_EVENT_PAGE = 500


def _document(text: str) -> dict:
    """A stored document; ``{}`` when the text is not a JSON object, which no model accepts."""
    try:
        doc = json.loads(text)
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


class SqliteSealedRows:
    """The raw-row half of ``SqliteStorageProvider``; see ``StorageProvider`` for what each method promises."""

    async def get_key_state(self) -> KeyState | None:
        text = await self._scalar("SELECT encryption FROM system_state WHERE id = 'singleton'")
        return None if text is None else KeyState.model_validate_json(text)

    async def set_key_state(self, state: KeyState | None) -> None:
        text = None if state is None else state.model_dump_json()
        await self._write("UPDATE system_state SET encryption = ? WHERE id = 'singleton'", text)

    async def raw_session_secret(self) -> str | None:
        return await self._scalar("SELECT session_secret FROM system_state WHERE id = 'singleton'")

    async def write_raw_session_secret(self, old: str | None, new: str | None) -> bool:
        sql = "UPDATE system_state SET session_secret = ? WHERE id = 'singleton' AND session_secret IS ?"
        return await self._write(sql, new, old) == 1

    async def raw_rows(
        self, model_cls: type[Identifiable], *, after: str = "", limit: int = 200,
    ) -> list[tuple[str, dict]]:
        table = await self._table_of(model_cls)
        sql = f'SELECT id, data FROM "{table}" WHERE id > ? ORDER BY id LIMIT ?'
        async with self.connection.execute(sql, (after, limit)) as cur:
            return [(row[0], _document(row[1])) for row in await cur.fetchall()]

    async def write_raw(self, model_cls: type[Identifiable], row_id: str, old: dict, new: dict | None) -> bool:
        table = await self._table_of(model_cls)
        async with self.connection.execute(f'SELECT data FROM "{table}" WHERE id = ?', (row_id,)) as cur:
            row = await cur.fetchone()
        if row is None or _document(row[0]) != old:
            return False
        # Matched on the exact text just read, so a write by another process in between is never overwritten.
        if new is None:
            return await self._write(f'DELETE FROM "{table}" WHERE id = ? AND data = ?', row_id, row[0]) == 1
        text = json.dumps(new, separators=(",", ":"))
        return await self._write(f'UPDATE "{table}" SET data = ? WHERE id = ? AND data = ?', text, row_id, row[0]) == 1

    async def drop_old_copies(self) -> None:
        """Rewrite the file and empty the write-ahead log, so a value that was replaced is gone from disk."""
        try:
            async with self._write_lock:
                async with self.connection.execute("VACUUM"):
                    pass
            # VACUUM may renumber rows, and full-text search finds a document by its row number: rebuild that index.
            await self.get_content_store().ensure_schema()  # takes the write lock itself
            async with self._write_lock:
                async with self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cur:
                    busy = (await cur.fetchone())[0]
        except sqlite3.OperationalError as exc:  # another process holds the database
            raise ProviderError(f"the database file could not be rewritten: {exc}") from exc
        if busy:
            raise ProviderError("the database is in use by another process: its write-ahead log still holds old copies")

    async def _table_of(self, model_cls: type[Identifiable]) -> str:
        handle = self.get_storage(model_cls)
        await handle._ensure_table()  # noqa: SLF001
        return handle._table  # noqa: SLF001

    async def _scalar(self, sql: str) -> Any:
        async with self.connection.execute(sql) as cur:
            row = await cur.fetchone()
        return None if row is None else row[0]

    async def _write(self, sql: str, *params: Any) -> int:
        async with self._write_guard() as should_commit:
            async with self.connection.execute(sql, params) as cur:
                changed = cur.rowcount
            if should_commit:
                await self.connection.commit()
        return changed


class SqliteEventRewrite:
    """``rewrite_payloads`` of ``SqliteEventStore``."""

    async def rewrite_payloads(self, kinds: Sequence[str], rewrite: Callable[[Any], Any]) -> int:
        if not kinds:
            return 0
        await self.ensure_schema()
        marks = ", ".join("?" for _ in kinds)
        sql = (
            f"SELECT id, payload FROM events WHERE id > ? AND entity_kind IN ({marks}) "
            f"ORDER BY id LIMIT {_EVENT_PAGE}"
        )
        changed = after = 0
        while True:
            async with self._conn.execute(sql, (after, *kinds)) as cur:
                rows = await cur.fetchall()
            if not rows:
                return changed
            after = rows[-1][0]
            updates = []
            for event_id, text in rows:
                old = json.loads(text)
                new = rewrite(old)
                if new != old:
                    updates.append((json.dumps(new, separators=(",", ":")), event_id))
            if updates:
                async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                    await self._conn.executemany("UPDATE events SET payload = ? WHERE id = ?", updates)
                    if should_commit:
                        await self._conn.commit()
                changed += len(updates)
