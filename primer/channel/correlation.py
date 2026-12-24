"""Persistent routing store: ``(channel_id, anchor)`` -> ChannelCorrelation, across restarts and processes.

The pair is unique (a lazily created index and atomic upserts), so two workers cannot make two rows for one gate and
resume it twice. Backends without a raw connection (test doubles) fall back to lookup-then-write.
"""

from __future__ import annotations

import hashlib
import json
import logging
import weakref
from datetime import datetime, timezone

from primer.model.channel_correlation import ChannelCorrelation
from primer.model.common import dump_for_storage
from primer.model.except_ import ConflictError
from primer.model.storage import OffsetPage
from primer.storage._ddl import execute_create_idempotent
from primer.storage.q import Q


logger = logging.getLogger(__name__)



# The JSONB table of ChannelCorrelation (see the storage backends' _table_name_for); the index DDL targets it.
_TABLE = "channelcorrelation"
_UNIQUE_INDEX = "channelcorrelation_channel_anchor_uniq"

#: Storage providers (one database and schema each) whose unique index this process has ensured. Module-level, not
#: per store: a store is built per event and per post, and every CREATE INDEX IF NOT EXISTS takes a table lock (W40).
_INDEX_ENSURED: "weakref.WeakSet[object]" = weakref.WeakSet()


class CorrelationStore:
    """CRUD over ChannelCorrelation on an initialized storage provider."""

    def __init__(self, storage_provider: object) -> None:
        self._sp = storage_provider

    # Internal helpers

    def _storage(self):
        return self._sp.get_storage(ChannelCorrelation)

    def _backend(self) -> str:
        """Classify the storage provider: ``"postgres"``, ``"sqlite"``, or
        ``"other"`` (no raw-connection upsert -- use the fallback path)."""
        cls = type(self._sp).__name__
        if cls == "PostgresStorageProvider":
            return "postgres"
        if cls == "SqliteStorageProvider":
            return "sqlite"
        return "other"

    async def lookup(self, channel_id: str, anchor: str) -> ChannelCorrelation | None:
        """Return the correlation record for *(channel_id, anchor)*, or ``None``."""
        page = await self._storage().find(
            Q(ChannelCorrelation)
            .where("channel_id", channel_id)
            .where("anchor", anchor)
            .build(),
            OffsetPage(offset=0, length=2),
        )
        return page.items[0] if page.items else None

    # Atomic upsert plumbing

    async def _ensure_unique_index(self) -> None:
        """Create the unique ``(channel_id, anchor)`` index once per storage provider, on the JSONB ``data`` scalars."""
        if self._sp in _INDEX_ENSURED:
            return
        backend = self._backend()
        # Touch the handle so the base table DDL has run before we index it.
        storage = self._storage()
        await storage.get("__index_bootstrap__")
        if backend == "postgres":
            schema = self._sp.schema
            sql = (
                f'CREATE UNIQUE INDEX IF NOT EXISTS "{_UNIQUE_INDEX}" '
                f'ON "{schema}"."{_TABLE}" '
                f"((data->>'channel_id'), (data->>'anchor'))"
            )
            async with self._sp.pool.acquire() as conn:
                # Two processes (or two concurrent claims) creating it at once race on pg_class; the loser treats it as present.
                await execute_create_idempotent(conn, sql)
            _INDEX_ENSURED.add(self._sp)
        elif backend == "sqlite":
            sql = (
                f'CREATE UNIQUE INDEX IF NOT EXISTS "{_UNIQUE_INDEX}" '
                f'ON "{_TABLE}" '
                "(json_extract(data, '$.channel_id'), "
                "json_extract(data, '$.anchor'))"
            )
            # Under _write_guard: SQLite DDL joins an open transaction() and rolls back with it.
            async with self._sp._write_guard() as should_commit:  # noqa: SLF001
                await self._sp.connection.execute(sql)
                if should_commit:
                    await self._sp.connection.commit()
            # Cache only a COMMITTED index: if an enclosing transaction rolls back, every later upsert would fail on the missing
            # index.
            if should_commit:
                _INDEX_ENSURED.add(self._sp)

    def _to_row(self, record: ChannelCorrelation) -> tuple[str, str]:
        """Dump a record to ``(id, data_json)`` -- mirrors the storage
        backends' own ``_to_row`` so the JSONB payload shape matches."""
        dumped = dump_for_storage(record)
        entity_id = dumped.pop("id")
        return entity_id, json.dumps(dumped)

    async def _atomic_upsert(self, record: ChannelCorrelation) -> ChannelCorrelation:
        """Insert ``record``, or update the row sharing its ``(channel_id, anchor)``; that row keeps its ``id``."""
        await self._ensure_unique_index()
        backend = self._backend()
        entity_id, data_json = self._to_row(record)
        if backend == "postgres":
            schema = self._sp.schema
            sql = (
                f'INSERT INTO "{schema}"."{_TABLE}" (id, data) '
                f"VALUES ($1, $2::jsonb) "
                f"ON CONFLICT ((data->>'channel_id'), (data->>'anchor')) "
                f"DO UPDATE SET data = EXCLUDED.data, updated_at = now() "
                f"RETURNING id, data"
            )
            async with self._sp.pool.acquire() as conn:
                row = await conn.fetchrow(sql, entity_id, data_json)
            data = row["data"]
            if isinstance(data, str):
                data = json.loads(data)
            data["id"] = row["id"]
            return ChannelCorrelation.model_validate(data)
        # sqlite
        sql = (
            f'INSERT INTO "{_TABLE}" (id, data) VALUES (?, ?) '
            "ON CONFLICT (json_extract(data, '$.channel_id'), "
            "json_extract(data, '$.anchor')) "
            "DO UPDATE SET data = excluded.data, updated_at = datetime('now') "
            "RETURNING id, data"
        )
        async with self._sp._write_guard() as should_commit:  # noqa: SLF001
            cur = await self._sp.connection.execute(sql, (entity_id, data_json))
            row = await cur.fetchone()
            if should_commit:
                await self._sp.connection.commit()
        data = json.loads(row[1])
        data["id"] = row[0]
        return ChannelCorrelation.model_validate(data)

    # Write helpers

    async def upsert_session(
        self,
        *,
        channel_id: str,
        anchor: str,
        workspace_id: str,
        session_id: str,
        tool_call_id: str,
        gate_id: str | None = None,
    ) -> ChannelCorrelation:
        """Create or update the ``kind="session"`` row, atomically on ``(channel_id, anchor)``.

        ``gate_id`` is the gate ``tool_call_id`` names; a reply is judged against it.
        """
        now = datetime.now(timezone.utc)
        record = ChannelCorrelation(
            channel_id=channel_id,
            anchor=anchor,
            kind="session",
            workspace_id=workspace_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            gate_id=gate_id,
            updated_at=now,
        )
        if self._backend() == "other":
            return await self._fallback_upsert(record)
        return await self._atomic_upsert(record)

    async def upsert_thread_session(
        self,
        *,
        channel_id: str,
        anchor: str,
        workspace_id: str,
        session_id: str,
    ) -> ChannelCorrelation:
        """Bind a platform thread to its session, with no gate (``tool_call_id`` None).

        A later ask_user upgrades the same row; :meth:`clear_gate` clears it again.
        """
        now = datetime.now(timezone.utc)
        record = ChannelCorrelation(
            channel_id=channel_id,
            anchor=anchor,
            kind="session",
            workspace_id=workspace_id,
            session_id=session_id,
            tool_call_id=None,
            updated_at=now,
        )
        if self._backend() == "other":
            return await self._fallback_upsert(record)
        return await self._atomic_upsert(record)

    async def claim_thread(self, *, channel_id: str, anchor: str) -> bool:
        """Claim a conversation with no session yet: insert its row only if it has none. True when this call did.

        The row id derives from the key, so two claims conflict on every backend. The claimer then calls
        :meth:`upsert_thread_session`, or :meth:`release_claim` when no session came of it.
        """
        if self._backend() != "other":
            await self._ensure_unique_index()
        digest = hashlib.sha256(f"{channel_id}\0{anchor}".encode()).hexdigest()[:32]
        try:
            await self._storage().create(ChannelCorrelation(
                id=f"channel-correlation-claim-{digest}", channel_id=channel_id, anchor=anchor,
                updated_at=datetime.now(timezone.utc),
            ))
        except ConflictError:
            return False
        return True

    async def release_claim(self, *, channel_id: str, anchor: str) -> None:
        """Drop a claim row no session was mapped onto. Best effort: a leftover only makes the next message wait."""
        try:
            record = await self.lookup(channel_id, anchor)
            if record is not None and record.session_id is None:
                await self._storage().delete(record.id)
        except Exception:  # noqa: BLE001 - see the docstring
            logger.warning("channel: releasing the claim on %s/%s failed", channel_id, anchor, exc_info=True)

    async def clear_gate(self, channel_id: str, anchor: str, tool_call_id: str | None = None) -> None:
        """Blank a resolved gate's ``tool_call_id``, keeping the mapping so the next reply steers the session.

        Only while ``tool_call_id`` (default: the open one) is still open: a newer question on the thread stays open.
        """
        existing = await self.lookup(channel_id, anchor)
        if existing is None or existing.tool_call_id is None:
            return
        await self._storage().patch_if(
            existing.id,
            {"tool_call_id": None, "gate_id": None, "updated_at": datetime.now(timezone.utc).isoformat()},
            where={"tool_call_id": [tool_call_id or existing.tool_call_id]},
        )

    async def clear_for_session(self, session_id: str) -> int:
        """Delete every mapping to ``session_id`` (session DELETE); returns the count."""
        removed = 0
        while True:
            page = await self._storage().find(
                Q(ChannelCorrelation).where("session_id", session_id).build(),
                OffsetPage(offset=0, length=200),
            )
            if not page.items:
                return removed
            for record in page.items:
                await self._storage().delete(record.id)
                removed += 1
            if len(page.items) < 200:
                return removed

    async def _fallback_upsert(
        self, record: ChannelCorrelation
    ) -> ChannelCorrelation:
        """Read-modify-write upsert for storage backends without a raw
        connection (test doubles). Preserves the existing row's id."""
        existing = await self.lookup(record.channel_id, record.anchor)
        if existing is not None:
            update = {
                "kind": record.kind,
                "workspace_id": record.workspace_id,
                "session_id": record.session_id,
                "tool_call_id": record.tool_call_id,
                "gate_id": record.gate_id,
                "updated_at": record.updated_at,
            }
            updated = existing.model_copy(update=update)
            await self._storage().update(updated)
            return updated
        await self._storage().create(record)
        return record

    async def list_for_channel(self, channel_id: str) -> list[ChannelCorrelation]:
        """Every correlation record of ``channel_id``."""
        results: list[ChannelCorrelation] = []
        offset = 0
        while True:
            page = await self._storage().find(
                Q(ChannelCorrelation).where("channel_id", channel_id).build(),
                OffsetPage(offset=offset, length=200),
            )
            results.extend(page.items)
            if len(page.items) < 200:
                break
            offset += 200
        return results

    async def clear(self, channel_id: str, anchor: str) -> None:
        """Delete the correlation record for *(channel_id, anchor)* if it exists."""
        existing = await self.lookup(channel_id, anchor)
        if existing is not None:
            await self._storage().delete(existing.id)


__all__ = ["CorrelationStore"]
