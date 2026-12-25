"""In-memory storage fakes."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.storage import CursorPageResponse, OffsetPageResponse
from primer.model.workspace_session import WorkspaceSession
from tests.conftest import _InMemoryStorage


class DictStorage:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def get(self, id: str) -> Any | None:
        return self._data.get(id)

    async def create(self, e: Any) -> Any:
        if e.id in self._data:
            raise ConflictError(f"id {e.id!r} already exists")
        self._data[e.id] = e
        return e

    async def update(self, e: Any) -> Any:
        if e.id not in self._data:
            raise NotFoundError(f"no entity with id {e.id!r}")
        self._data[e.id] = e
        return e

    async def update_unless(
        self,
        e,
        *,
        field,
        forbidden,
        conn=None,
    ):
        current = self._data.get(e.id)
        if current is None:
            raise NotFoundError(f"no entity with id {e.id!r}")
        if getattr(current, field, None) == forbidden:
            return None
        self._data[e.id] = e
        return e

    async def patch_if(self, id, patch=None, *, where, set_paths=None, conn=None):
        """The storage contract's guarded field write, with the reference semantics (the reply-binding tools write the binding only)."""
        from tests.storage._patch_reference import patch_model

        current = self._data.get(id)
        if current is None:
            raise NotFoundError(f"no entity with id {id!r}")
        updated = patch_model(current, patch, where=where, set_paths=set_paths)
        if updated is not None:
            self._data[id] = updated
        return updated

    async def delete(self, id: str) -> None:
        if id not in self._data:
            raise NotFoundError(f"no entity with id {id!r}")
        del self._data[id]

    async def list(self, page, *, order_by=None):
        items = list(self._data.values())
        from primer.model.storage import OffsetPage

        if isinstance(page, OffsetPage):
            sliced = items[page.offset : page.offset + page.length]
            return OffsetPageResponse(
                offset=page.offset,
                length=len(sliced),
                total=len(items),
                items=sliced,
            )
        offset = int(page.cursor) if page.cursor else 0
        sliced = items[offset : offset + page.length]
        next_cursor = (
            str(offset + page.length) if offset + page.length < len(items) else None
        )
        return CursorPageResponse(next_cursor=next_cursor, items=sliced)

    async def find(self, predicate, page, *, order_by=None):
        return await self.list(page, order_by=order_by)


class DictStorageProvider:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def __init__(self) -> None:
        self._stores: dict[type, DictStorage] = {}

    def get_storage(self, cls: type) -> DictStorage:
        return self._stores.setdefault(cls, DictStorage())

    async def initialize(self) -> None:
        return

    async def aclose(self) -> None:
        return


class GetPutStorage:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def get(self, id: str) -> Any | None:
        return self._data.get(id)

    def put(self, entity: Any) -> None:
        self._data[entity.id] = entity


class GetPutStorageProvider:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def __init__(self) -> None:
        self._stores: dict[type, GetPutStorage] = {}

    def get_storage(self, cls: type) -> GetPutStorage:
        return self._stores.setdefault(cls, GetPutStorage())


class PoolHolder:
    def __init__(self, pool) -> None:
        self.pool = pool


class CountingStorage:
    """Delegates everything, counts what ``find`` returns."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.find_calls = 0
        self.rows_read = 0

    async def find(self, predicate: Any, page: Any, **kwargs: Any) -> Any:
        self.find_calls += 1
        result = await self._inner.find(predicate, page, **kwargs)
        self.rows_read += len(result.items)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class FakeStorage(_InMemoryStorage):
    """One session row; ``updated`` lists every row the adapter wrote (its release is one field-scoped
    ``patch_if``), ``_session`` is the stored row."""

    def __init__(self, session: WorkspaceSession) -> None:
        super().__init__(WorkspaceSession)
        self._data[session.id] = session
        self.updated: list[WorkspaceSession] = []

    @property
    def _session(self) -> WorkspaceSession:
        return next(iter(self._data.values()))

    async def patch_if(self, id, patch=None, *, where, set_paths=None, conn=None):
        written = await super().patch_if(id, patch, where=where, set_paths=set_paths, conn=conn)
        if written is not None:
            self.updated.append(written)
        return written


def mock_storage_provider(items: list) -> tuple[MagicMock, MagicMock]:
    storage = MagicMock()
    storage.list = AsyncMock(return_value=MagicMock(items=items))
    storage.find = AsyncMock(return_value=MagicMock(items=[], next_cursor=None))
    storage.patch_if = AsyncMock(return_value=MagicMock())
    sp = MagicMock()
    sp.get_storage = MagicMock(return_value=storage)
    return sp, storage


class MemArtifacts:
    def __init__(self):
        from primer.int.artifact_storage import ArtifactBlob
        self._cls = ArtifactBlob
        self.blobs = {}
        self._n = 0

    async def put(self, *, data, mime_type, filename=None):
        self._n += 1
        aid = f"artifact-{self._n}"
        self.blobs[aid] = self._cls(data=data, mime_type=mime_type, filename=filename)
        return aid

    async def get(self, aid):
        return self.blobs.get(aid)


class EmptyStorageProvider:
    """A storage provider with a system state and no tables."""

    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def get_storage(self, model):
        return None
