"""Abstract storage backend: one :class:`Storage` per :class:`~primer.model.common.Identifiable` model type.

Backends MUST support offset and cursor pagination and evaluate :class:`~primer.model.storage.Predicate` with the same
semantics.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any, Generic, TypeVar

from primer.model.common import Identifiable
from primer.model.storage import (
    CursorPageResponse,
    OffsetPageResponse,
    OrderBy,
    PageRequest,
    Predicate,
)


ModelT = TypeVar("ModelT", bound=Identifiable)


class Storage(ABC, Generic[ModelT]):
    """Provider-agnostic CRUD and search for one model type."""

    async def delete_if(
        self, id: str, *, where: Mapping[str | tuple[str, ...], Sequence[Any]], conn: Any | None = None,
    ) -> bool:
        """Delete iff the stored document matches nonempty typed guards; a missing or mismatched row returns False
        without CDC.

        Without a ``locking_transaction`` token it opens its own; True holds only if the unit commits; no gap lock.
        Unsupported backends MUST refuse, never read, check and delete.
        """
        raise NotImplementedError("guarded transactional deletion is unsupported")

    async def get_for_update(self, id: str, *, conn: Any) -> ModelT | None:
        """Lock and read a row in a locking transaction; a missing row is not locked against insert. Lock several rows
        in one consistent order.
        """
        raise NotImplementedError("transactional row locking is unsupported")

    @abstractmethod
    async def get(self, id: str, *, conn: Any | None = None) -> ModelT | None:
        """The entity, or ``None`` if missing (backend errors propagate). ``conn`` reads inside the caller's transaction
        (pool-less backends ignore it).

        Raises ``RowDecodeError`` for a row the model cannot decode; the message never holds stored values.
        """

    @abstractmethod
    async def create(self, entity: ModelT, *, conn: Any | None = None) -> ModelT:
        """Insert and return the stored entity; ``ConflictError`` on a duplicate id. ``conn`` commits it with the
        caller's transaction.

        A ``RowDecodeError`` on the read-back means the write already committed.
        """

    @abstractmethod
    async def update(self, entity: ModelT, *, conn: Any | None = None) -> ModelT:
        """Replace by ``entity.id`` and return the stored entity; ``NotFoundError`` if missing. ``conn`` and
        ``RowDecodeError`` as in :meth:`create`.
        """

    @abstractmethod
    async def update_unless(
        self, entity: ModelT, *, field: str, forbidden: Any,
        conn: Any | None = None,
    ) -> ModelT | None:
        """:meth:`update`, atomically skipped (returns ``None``) if the row's CURRENT top-level ``field`` equals
        ``forbidden``.

        Use it wherever a stale snapshot must not resurrect a row that left eligibility.
        """

    @abstractmethod
    async def patch_if(
        self,
        id: str,
        patch: Mapping[str, Any] | None = None,
        *,
        where: Mapping[str | tuple[str, ...], Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None = None,
        conn: Any | None = None,
    ) -> ModelT | None:
        """Write only the named fields of one row, iff its CURRENT document matches ``where``, in one guarded statement.

        ``None`` if ``where`` failed, ``NotFoundError`` if the row is gone, ``PatchSpecError`` for a bad spec; take
        compared values from ``raw_generation``.
        Full rules: docs/dev/architecture/storage.md.
        """

    async def patch_if_or_current(
        self,
        id: str,
        patch: Mapping[str, Any] | None = None,
        *,
        where: Mapping[str | tuple[str, ...], Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None = None,
        conn: Any | None = None,
    ) -> tuple[ModelT | None, ModelT | None]:
        """:meth:`patch_if`, but a rejected write answers ``(None, current)``, else ``(written, None)``; it raises the
        same.
        """
        written = await self.patch_if(id, patch, where=where, set_paths=set_paths, conn=conn)
        if written is not None:
            return written, None
        return None, await self.get(id, conn=conn)

    @abstractmethod
    async def delete(self, id: str, *, conn: Any | None = None) -> None:
        """Remove by id, raising ``NotFoundError`` if missing; ``conn`` as in :meth:`create`."""

    @abstractmethod
    async def list(
        self,
        page: PageRequest,
        *,
        order_by: list[OrderBy] | None = None,
    ) -> OffsetPageResponse[ModelT] | CursorPageResponse[ModelT]:
        """A page of every entity; the response kind mirrors the request.

        Cursor pages need a total order: backends MUST add ``id`` as a secondary sort, put NULL keys LAST and page
        across that boundary without loss.
        One undecodable row fails the page (``RowDecodeError``).
        """

    async def count_by(self, field: str, values: Sequence[str], predicate: Predicate | None = None) -> dict[str, int]:
        """``{value: count}`` for each of ``values`` of a text ``field`` (absent when zero); SQL backends group, this
        default pages rows.
        """
        from collections import Counter

        from primer.model.storage import FieldRef, OffsetPage, Op, Predicate as _Predicate, Value

        if not values:
            return {}
        match: _Predicate = _Predicate(left=FieldRef(name=field), op=Op.IN, right=Value(value=list(values)))
        if predicate is not None:
            match = _Predicate(left=match, op=Op.AND, right=predicate)
        counts: Counter[str] = Counter()
        offset = 0
        while True:
            page = await self.find(match, OffsetPage(offset=offset, length=200, want_total=False))
            for row in page.items:
                counts[getattr(row, field)] += 1
            if len(page.items) < 200:
                return dict(counts)
            offset += 200

    # Whether ``Op.IN`` against ``IdsOf`` is a subquery; a backend without it reads an empty ``IN``, so build one only
    # when this is true.
    supports_ids_of: bool = False

    async def find_ids(self, predicate: Predicate | None) -> list[tuple[str, dict[str, Any] | None]]:
        """``(id, access)`` of every matching row, ordered by id, without decoding rows; SQL backends override with a
        two-column keyset query.
        """
        from primer.model.storage import OffsetPage

        out: list[tuple[str, dict[str, Any] | None]] = []
        offset = 0
        while True:
            page = await self.find(predicate, OffsetPage(offset=offset, length=200, want_total=False))
            for row in page.items:
                access = getattr(row, "access", None)
                out.append((row.id, access.model_dump(mode="json") if access is not None else None))
            if len(page.items) < 200:
                break
            offset += 200
        out.sort(key=lambda pair: pair[0])
        return out

    @abstractmethod
    async def find(
        self,
        predicate: Predicate | None,
        page: PageRequest,
        *,
        order_by: list[OrderBy] | None = None,
        conn: Any | None = None,
    ) -> OffsetPageResponse[ModelT] | CursorPageResponse[ModelT]:
        """A page filtered by ``predicate`` (``None`` is :meth:`list`); ``conn`` reads inside the caller's transaction,
        seeing its own writes.

        Raises ``BadRequestError`` for a predicate the backend cannot translate, ``RowDecodeError`` as :meth:`list`.
        """
