"""Top-level shared fixtures available to all test sub-packages.

The ``fake_storage_provider`` fixture is defined here so both
``tests/api/`` and ``tests/storage/`` (and any future package) can
use it without duplication.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import asyncio
import copy
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Generic, TypeVar
from functools import wraps

import pytest

from primer.events.memory_store import InMemoryEventStore
from primer.int.storage_provider import StorageProvider
from primer.model.event import Event
from primer.storage._locking import (
    LockingTransaction, locking_context, current_transaction, model_operation, prepared_models, require_transaction,
)
from primer.model.common import Identifiable
from primer.model.except_ import BadRequestError, ConfigError, ConflictError, NotFoundError
from primer.model.storage import (
    CursorPage,
    CursorPageResponse,
    FieldRef,
    OffsetPage,
    OffsetPageResponse,
    Op,
    Predicate,
    Value,
)
from primer.secret import registry as _secret_registry


_T = TypeVar("_T", bound=Identifiable)


def _fake_serialized(fn):
    @wraps(fn)
    async def run(self, *args, **kwargs):
        if self._owner is None:
            return await fn(self, *args, **kwargs)
        async with self._owner._guard():
            if current_transaction() is not None:
                detached = {key: value if key == "conn" else copy.deepcopy(value) for key, value in kwargs.items()}
                result = await fn(self, *copy.deepcopy(args), **detached)
                return copy.deepcopy(result)
            return await fn(self, *args, **kwargs)
    return run


class _LockingFakeEventStore(InMemoryEventStore):
    """Stage only token-owned CDC; unrelated event appends stay independent."""
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    async def append(self, *, conn=None, **kwargs):
        if not isinstance(conn, LockingTransaction):
            if current_transaction() is not None:
                raise ConfigError("thread the locking token through event append")
            # Do not publish a later event ID ahead of a pending token-owned ID.
            async with self.owner._guard():
                return await super().append(conn=conn, **kwargs)
        if current_transaction() is not conn or self.owner._guard_task is not asyncio.current_task():
            raise ConfigError("event append requires the current transaction and its owner guard")
        conn.check(self.owner, next(iter(conn.models)))
        # Reserve a unique ID now, but publish only with the owning model unit.
        # This path has no suspension and cannot expose an uncommitted event.
        kwargs = dict(kwargs)
        kwargs["occurred_at"] = kwargs.get("occurred_at") or datetime.now(UTC)
        event = Event(id=self._next_id, **kwargs)
        self._next_id += 1
        conn._fake_events.append(event)
        return event.id

    def publish(self, pending):
        self._events = sorted([*self._events, *pending], key=lambda event: event.id)


class _InMemoryStorage(Generic[_T]):
    """Bare-bones in-memory ``Storage[T]`` for tests."""

    def __init__(self, model_cls: type[_T], owner=None) -> None:
        self._cls = model_cls
        self._owner = owner
        self._data: dict[str, _T] = {}
        # Stored documents that differ from a fresh dump of the model (see ``patch_if`` / ``seed_raw``). A
        # whole-document write replaces the stored document with the model's dump, so it drops the entry.
        self._raw: dict[str, tuple[_T, dict[str, Any]]] = {}

    def locking_identity(self):
        name = self._cls.__name__.lower()
        return self._owner, self._cls, "sessions" if name in ("session", "workspacesession") else name

    @model_operation
    async def get_for_update(self, id: str, *, conn) -> _T | None:
        require_transaction(conn, self._owner, self._cls)
        result = await self.get(id, conn=conn)
        if result is not None:
            conn.hold_key(self.locking_identity()[2], id)
        return result

    @model_operation
    @_fake_serialized
    async def get(self, id: str, *, conn=None) -> _T | None:
        return self._data.get(id)

    @model_operation
    @_fake_serialized
    async def create(self, entity: _T, *, conn=None) -> _T:
        if entity.id in self._data:
            raise ConflictError(f"id {entity.id!r} already exists")
        self._data[entity.id] = entity
        self._raw.pop(entity.id, None)
        return entity

    @model_operation
    @_fake_serialized
    async def update(self, entity: _T, *, conn=None) -> _T:
        if entity.id not in self._data:
            raise NotFoundError(f"no entity with id {entity.id!r}")
        self._data[entity.id] = entity
        self._raw.pop(entity.id, None)
        return entity

    @model_operation
    @_fake_serialized
    async def update_unless(
        self, entity: _T, *, field: str, forbidden: Any, conn=None,
    ) -> _T | None:
        current = self._data.get(entity.id)
        if current is None:
            raise NotFoundError(f"no entity with id {entity.id!r}")
        if _resolve_field(current, field) == forbidden:
            return None
        self._data[entity.id] = entity
        self._raw.pop(entity.id, None)
        return entity

    @model_operation
    @_fake_serialized
    async def patch_if(
        self, id: str, patch=None, *, where, set_paths=None, conn=None,
    ) -> _T | None:
        """The pure-Python statement of ``Storage.patch_if`` (see tests/storage/_patch_reference.py).

        Like the backends it works on the RAW stored document: keys the model does not read survive a patch,
        a guard is evaluated against what is stored (not a re-dump of the model), and the fields a patch wrote
        are stored in canonical form.
        """
        from primer.storage._patch import validate_patch
        from tests.storage._patch_reference import check_known_fields_reference, patch_if_reference

        current = self._data.get(id)
        if current is None:
            # the spec (and the field names) are validated first on every backend, then the row is looked up
            patch_d, paths_d, _ = validate_patch(patch, set_paths, where)
            check_known_fields_reference(self._cls, patch_d, paths_d)
            raise NotFoundError(f"no entity with id {id!r}")
        out = patch_if_reference(
            self._cls, id, self._raw_doc(id, current), patch, where=where, set_paths=set_paths,
        )
        if out is None:
            return None
        produced, updated = out
        self._data[id] = updated
        self._raw[id] = (updated, produced)
        return updated

    @model_operation
    @_fake_serialized
    async def patch_if_or_current(
        self, id: str, patch=None, *, where, set_paths=None, conn=None,
    ) -> tuple[_T | None, _T | None]:
        """``patch_if``, answering a rejection with the row as it stands (``Storage.patch_if_or_current``)."""
        written = await self.patch_if(id, patch, where=where, set_paths=set_paths, conn=conn)
        if written is not None:
            return written, None
        return None, self._data.get(id)

    def _raw_doc(self, id: str, current: _T) -> dict[str, Any]:
        """What a backend would hold for this row: the raw document if a patch or a seed wrote one, else the
        model's own dump (which is what ``create`` and ``update`` store)."""
        entry = self._raw.get(id)
        if entry is not None and entry[0] is current:      # a direct ``_data[id] = ...`` assignment invalidates it
            return entry[1]
        from primer.model.common import dump_for_storage

        return {k: v for k, v in dump_for_storage(current).items() if k != "id"}

    def seed_raw(self, id: str, doc: dict[str, Any]) -> _T:
        """Install a stored document exactly as given (a row written by an older build, with keys the model no
        longer reads or without keys it now defaults)."""
        entity = self._cls.model_validate({**doc, "id": id})
        self._data[id] = entity
        self._raw[id] = (entity, dict(doc))
        return entity

    @model_operation
    async def delete_if(self, id: str, *, where, conn=None) -> bool:
        from primer.access.acting import actor_label, acting_person
        from primer.events.registry import kind_for_model
        from primer.storage._patch import document_matches, normalise_where, validate_where

        where_d = validate_where(where)
        if not isinstance(id, str):
            raise ConfigError("locking row id must be a string")
        if self._owner is None:
            raise NotImplementedError("delete_if needs a provider-backed fake")
        if conn is None:
            if self._owner._ordinary_transactions.get(asyncio.current_task(), 0):
                raise ConfigError("delete_if does not support legacy/raw transactions")
            async with self._owner.locking_transaction(models=(self._cls,)) as token:
                return await self.delete_if(id, where=where_d, conn=token)
        require_transaction(conn, self._owner, self._cls)
        current = self._data.get(id)
        if current is None or not document_matches(self._raw_doc(id, current), normalise_where(self._cls, where_d)):
            return False
        del self._data[id]
        self._raw.pop(id, None)
        kind = kind_for_model(self._cls)
        if kind is not None:
            await self._owner.get_event_store().append(event_type=f"{kind}.deleted", actor=actor_label(acting_person()),
                                                     entity_kind=kind, entity_id=id, payload={"id": id}, conn=conn)
        return True

    @model_operation
    @_fake_serialized
    async def delete(self, id: str, *, conn=None) -> None:
        if id not in self._data:
            raise NotFoundError(f"no entity with id {id!r}")
        del self._data[id]
        self._raw.pop(id, None)

    @model_operation
    @_fake_serialized
    async def list(self, page, *, order_by=None):
        items = list(self._data.values())
        # Honor order_by (additive; mirrors find) so endpoints that list +
        # order, e.g. tool_approval/records by decided_at desc, get a stable
        # ordered page as the real sqlite/postgres backends would.
        if order_by:
            for ob in reversed(order_by):
                field = ob.field
                desc = ob.direction == "desc"
                items.sort(
                    key=lambda e, f=field: (
                        _resolve_field(e, f) is None,
                        _resolve_field(e, f) if _resolve_field(e, f) is not None else 0,
                    ),
                    reverse=desc,
                )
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
        next_cursor: str | None = None
        if offset + page.length < len(items):
            next_cursor = str(offset + page.length)
        return CursorPageResponse(next_cursor=next_cursor, items=sliced)

    @model_operation
    @_fake_serialized
    async def count_by(self, field, values, predicate=None):
        """``Storage.count_by`` over the stored rows."""
        wanted = set(values)
        counts: dict[str, int] = {}
        for e in self._data.values():
            key = getattr(e, field, None)
            if key in wanted and (predicate is None or _eval_predicate(e, predicate)):
                counts[key] = counts.get(key, 0) + 1
        return counts

    @model_operation
    @_fake_serialized
    async def find_ids(self, predicate):
        """``(id, access)`` of every match, ordered by id (the ``Storage.find_ids`` contract)."""
        rows = [e for e in self._data.values() if predicate is None or _eval_predicate(e, predicate)]
        return sorted(
            ((e.id, e.access.model_dump(mode="json") if getattr(e, "access", None) is not None else None) for e in rows), key=lambda pair: pair[0],
        )

    @model_operation
    @_fake_serialized
    async def find(self, predicate, page, *, order_by=None, conn=None):
        # ``conn`` (the caller's open transaction connection) is accepted for the Storage
        # protocol and ignored: the in-memory store reads its own dict, so an in-transaction
        # re-read (DocumentTreeService's post-write child-set diff) already sees its own writes.
        if predicate is None:
            return await self.list(page, order_by=order_by)
        items = [e for e in self._data.values() if _eval_predicate(e, predicate)]
        # Honor order_by so DESC paginations (e.g. chat-history tail
        # fetch) get the expected last-N slice. Stable multi-key sort
        # by reversing key order. None values sort last.
        if order_by:
            for ob in reversed(order_by):
                field = ob.field
                desc = ob.direction == "desc"
                items.sort(
                    key=lambda e, f=field: (
                        _resolve_field(e, f) is None,
                        _resolve_field(e, f) if _resolve_field(e, f) is not None else 0,
                    ),
                    reverse=desc,
                )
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
        next_cursor: str | None = None
        if offset + page.length < len(items):
            next_cursor = str(offset + page.length)
        return CursorPageResponse(next_cursor=next_cursor, items=sliced)


def _resolve_field(entity: Any, path: str) -> Any:
    """Walk a dotted path against a Pydantic model / dict.

    Supports ``id``, ``status``, ``binding.agent_id`` -- the patterns the
    sessions router emits. Returns ``None`` for any unresolvable segment
    so a missing field naturally fails an ``EQ`` comparison.
    """
    cur: Any = entity
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            cur = getattr(cur, part, None)
    # Coerce Enums to their string value so EQ against a Value(value=str)
    # behaves like the Postgres translator (which compares text).
    from enum import Enum
    if isinstance(cur, Enum):
        return cur.value
    return cur


def _like_match(value: str, pattern: str, *, case_insensitive: bool) -> bool:
    """Emulate SQL ``LIKE`` / ``ILIKE`` (``ESCAPE '\\'``) for the fake store.

    Translates the SQL pattern to a regex: ``%`` -> ``.*``, ``_`` -> ``.``, and
    a backslash escapes the next metacharacter to a literal. Mirrors the
    ``ESCAPE '\\'`` clause the SQL backends emit so the ``?q=`` escape test
    behaves identically over the in-memory provider.
    """
    import re

    out: list[str] = ["^"]
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if ch == "%":
            out.append(".*")
        elif ch == "_":
            out.append(".")
        else:
            out.append(re.escape(ch))
        i += 1
    out.append("$")
    flags = re.DOTALL | (re.IGNORECASE if case_insensitive else 0)
    return re.match("".join(out), value, flags) is not None


def _eval_predicate(entity: Any, node: Any) -> bool:
    """Tiny predicate evaluator for the in-memory test storage.

    Supports EQ / NE / GT / LT / GE / LE / LIKE / ILIKE / CONTAINS /
    IN / IS_NULL / IS_NOT_NULL / AND / OR -- the operators the API routers
    actually emit when translating query params (LIKE/ILIKE back the
    ``?q=`` search) or declarative checks (CONTAINS backs
    ``ReferenceCheck(op=Op.CONTAINS)``, array-membership reference
    checks like "is this profile a member of any aggregate"). Other
    operators fall through to ``True`` (the test storage is
    intentionally minimal) -- CONTAINS is deliberately NOT one of them:
    an unimplemented array-membership check silently matching every row
    turns a reference-integrity block into a false positive on every
    delete, which is worse than an explicit NotImplementedError would
    have been.
    """
    if isinstance(node, Predicate):
        if node.op in (Op.AND, Op.OR):
            left = _eval_predicate(entity, node.left)
            right = _eval_predicate(entity, node.right)
            return (left and right) if node.op == Op.AND else (left or right)
        # Unary null check: only the left FieldRef matters.
        if node.op in (Op.IS_NULL, Op.IS_NOT_NULL):
            if not isinstance(node.left, FieldRef):
                return True
            actual = _resolve_field(entity, node.left.name)
            if node.op == Op.IS_NULL:
                return actual is None
            return actual is not None
        # Comparison: left is a FieldRef, right is a Value.
        if isinstance(node.left, FieldRef) and isinstance(node.right, Value):
            actual = _resolve_field(entity, node.left.name)
            expected = node.right.value
            if node.op == Op.EQ:
                return actual == expected
            if node.op == Op.NE:
                return actual != expected
            if isinstance(actual, datetime) and isinstance(expected, str):
                # The ordering predicates the sweeps bind against the ISO
                # text the backends hold (Z form for UTC); a chronological
                # compare of the parsed bound is the same judgement for
                # that uniform shape.
                expected = datetime.fromisoformat(expected)
            if node.op == Op.GT:
                return actual is not None and actual > expected
            if node.op == Op.LT:
                return actual is not None and actual < expected
            if node.op == Op.GE:
                return actual is not None and actual >= expected
            if node.op == Op.LE:
                return actual is not None and actual <= expected
            if node.op in (Op.LIKE, Op.ILIKE):
                if actual is None or not isinstance(expected, str):
                    return False
                return _like_match(
                    str(actual),
                    expected,
                    case_insensitive=(node.op == Op.ILIKE),
                )
            if node.op == Op.CONTAINS:
                if not isinstance(actual, (list, tuple)):
                    return False
                return expected in actual
            if node.op == Op.IN:
                # Membership of the field value in the right operand's list (the access
                # list scopes of primer/access emit IN; a missing field matches nothing).
                if actual is None or not isinstance(expected, (list, tuple, set, frozenset)):
                    return False
                return actual in expected
        return True
    return True


class _FakeContentStore:
    """In-memory ``DocumentContentStore`` for the fake provider.

    Holds bodies keyed by document id with the same
    ``UNIQUE(collection_id, path)`` semantics as the real backends, so the
    path-addressed :class:`DocumentService` (and the routes that wrap it)
    works over the fake provider too. ``conn`` is accepted and ignored: the
    fake provider's ``transaction()`` is a no-op context manager.
    """

    def __init__(self) -> None:
        # document_id -> ContentRow
        self._rows: dict[str, Any] = {}

    async def ensure_schema(self) -> None:
        return

    async def get(self, document_id: str, *, conn: Any | None = None) -> str | None:
        row = self._rows.get(document_id)
        return row.content if row is not None else None

    async def get_by_path(self, collection_id, path, *, conn=None):
        for row in self._rows.values():
            if row.collection_id == collection_id and row.path == path:
                return row
        return None

    async def resolve_id(self, collection_id, path, *, conn=None):
        row = await self.get_by_path(collection_id, path)
        return row.document_id if row is not None else None

    async def upsert(
        self, *, document_id, collection_id, path, content, conn=None
    ) -> None:
        from primer.int.document_content import ContentRow

        owner = await self.resolve_id(collection_id, path)
        if owner is not None and owner != document_id:
            raise ConflictError(
                f"path {path!r} already taken in collection {collection_id!r}"
            )
        self._rows[document_id] = ContentRow(
            document_id=document_id,
            collection_id=collection_id,
            path=path,
            content=content,
        )

    async def delete(self, document_id, *, conn=None) -> None:
        self._rows.pop(document_id, None)

    async def delete_collection(self, collection_id, *, conn=None) -> int:
        gone = [k for k, row in self._rows.items() if row.collection_id == collection_id]
        for key in gone:
            del self._rows[key]
        return len(gone)

    async def move(self, document_id, new_path, *, conn=None) -> None:
        row = self._rows.get(document_id)
        if row is None:
            raise NotFoundError(f"no content row for document {document_id!r}")
        owner = await self.resolve_id(row.collection_id, new_path)
        if owner is not None and owner != document_id:
            raise ConflictError(
                f"path {new_path!r} already taken in collection "
                f"{row.collection_id!r}"
            )
        self._rows[document_id] = row.model_copy(update={"path": new_path})

    async def list(
        self, collection_id, *, prefix=None, limit=None, after_path=None
    ):
        if limit is not None and limit < 1:
            raise BadRequestError("limit must be at least 1")
        from primer.int.document_content import ContentListEntry

        entries = [
            ContentListEntry(
                document_id=r.document_id,
                path=r.path,
                size=len(r.content.encode("utf-8")),
            )
            for r in self._rows.values()
            if r.collection_id == collection_id
            and (prefix is None or r.path.startswith(prefix))
            and (after_path is None or r.path > after_path)
        ]
        entries.sort(key=lambda e: e.path)
        if limit is not None:
            entries = entries[:limit]
        return entries


class _NoOpTransaction:
    """No-op async context manager for the fake provider's ``transaction()``.

    Yields ``None`` as the connection handle: the fake storage + content
    store ignore ``conn`` and mutate their in-memory dicts directly, so
    there is nothing to commit or roll back.
    """

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc) -> bool:
        return False


#: Profile ids the suite's agent fixtures reference. Shaped
#: ``<provider>--<model>``, matching what migration m002 synthesises.
_TEST_PROFILE_IDS: tuple[str, ...] = (
    "p--m",
    "llm-p--m",
    "x--m",
    "p1--m1",
    "prov--model",
    "prov-1--m1",
    "prov-1--m-1",
    "openai-1--gpt-4o-mini",
    "anthropic-1--claude-sonnet-4-6",
)


async def seed_model_profile(
    storage_provider,
    profile_id: str = "p--m",
    *,
    context_length: int = 128_000,
    config=None,
):
    """Create one ModelProfile row, deriving provider and model from the id.

    For tests running against a real storage backend (where the fake's
    pre-seeding does not apply), or needing a profile with non-default
    config. Idempotent: returns the existing row if one is already there.
    """
    from primer.model.access import Access
    from primer.model.model_profile import ModelProfile, ModelProfileConfig

    store = storage_provider.get_storage(ModelProfile)
    existing = await store.get(profile_id)
    if existing is not None:
        return existing
    provider_id, _, model_name = profile_id.partition("--")
    return await store.create(
        ModelProfile(
            id=profile_id,
            description=f"Test profile {profile_id}.",
            provider_id=provider_id,
            model_name=model_name,
            context_length=context_length,
            config=config or ModelProfileConfig(),
            access=Access(public=True),  # a test fixture stands in for a platform-written row
        )
    )


class _FakeStorageProvider(StorageProvider):
    """In-memory ``StorageProvider`` returning ``_InMemoryStorage`` per model. It stores nothing sealed."""

    def __init__(self) -> None:
        self._stores: dict[type, _InMemoryStorage[Any]] = {}
        self._guard_lock = asyncio.Lock()
        self._guard_task = None
        self._migration_lock = asyncio.Lock()
        self._ordinary_transactions = {}
        self._content_store = _FakeContentStore()
        self._bootstrap_completed_at: datetime | None = None
        self._schema_version: int = 1
        self._last_migration_at: datetime | None = None
        self._seed_model_profiles()

    def _seed_model_profiles(self) -> None:
        """Pre-seed the suite's standard ModelProfile vocabulary.

        Model resolution became storage-backed with the profile cutover:
        an agent names a profile id, and the resolver reads that row. Tests
        across the suite build agents from a small fixed set of ids shaped
        ``<provider>--<model>`` (the same rule migration m002 synthesises
        with), so seeding them once here keeps every agent-building fixture
        runnable instead of making each test restate the same rows.

        Tests that need a profile with non-default config, or that run
        against a real storage backend rather than this fake, should call
        :func:`seed_model_profile` explicitly.
        """
        from primer.model.access import Access
        from primer.model.model_profile import ModelProfile

        store = self.get_storage(ModelProfile)
        for profile_id in _TEST_PROFILE_IDS:
            provider_id, _, model_name = profile_id.partition("--")
            store._data[profile_id] = ModelProfile(
                id=profile_id,
                description=f"Test profile {profile_id}.",
                provider_id=provider_id,
                model_name=model_name,
                context_length=128_000,
                # The standard vocabulary stands in for platform-written and pre-existing rows, which are public.
                access=Access(public=True),
            )

    def get_storage(self, model_class: type[_T]) -> _InMemoryStorage[_T]:
        return self._stores.setdefault(model_class, _InMemoryStorage(model_class, self))

    @asynccontextmanager
    async def _guard(self):
        if self._guard_task is asyncio.current_task():
            yield
            return
        async with self._guard_lock:
            self._guard_task = asyncio.current_task()
            try:
                yield
            finally:
                self._guard_task = None

    @asynccontextmanager
    async def locking_transaction(self, *, models):
        if (current_transaction() is not None or self._guard_task is asyncio.current_task()
                or self._ordinary_transactions.get(asyncio.current_task(), 0)):
            raise ConfigError("locking_transaction is not re-entrant")
        models = prepared_models(models)
        for model in models:
            self.get_storage(model)
        scope = None
        body_failure = None
        rolled_back = False
        try:
            async with self._guard():
                before = {model: copy.deepcopy((store._data, store._raw)) for model, store in self._stores.items()}
                for store in self._stores.values():
                    store._data, store._raw = copy.deepcopy((store._data, store._raw))
                scope = LockingTransaction(self, None, models)
                scope._fake_events = []
                token = locking_context.set(scope)
                try:
                    yield scope
                    scope.ensure_committable()
                except BaseException as exc:
                    body_failure = exc
                    for model, store in self._stores.items():
                        store._data, store._raw = before.get(model, ({}, {}))
                    rolled_back = True
                    raise
                else:
                    # Publication is COMMIT, not a body rollback. This fake's
                    # publisher is synchronous under the owner guard: restore
                    # both snapshots on error, but never issue a retry receipt.
                    if scope._fake_events:
                        events = self.get_event_store()
                        before_events = list(events._events)
                        try:
                            events.publish(scope._fake_events)
                        except BaseException:
                            for model, store in self._stores.items():
                                store._data, store._raw = before.get(model, ({}, {}))
                            events._events = before_events
                            # Reserved IDs are intentionally not rewound. Every
                            # append/reservation shares this guard or token.
                            raise
                finally:
                    scope.active = False
                    locking_context.reset(token)
        except BaseException as exc:
            if scope is not None and exc is body_failure and rolled_back:
                scope.rollback_complete = True
            raise

    def get_content_store(self) -> Any:
        return self._content_store

    def get_event_store(self) -> Any:
        if not hasattr(self, "_event_store"):
            self._event_store = _LockingFakeEventStore(self)
        return self._event_store

    @asynccontextmanager
    async def transaction(self) -> Any:
        if current_transaction() is not None:
            raise ConfigError("cannot mix transaction and locking_transaction")
        task = asyncio.current_task()
        self._ordinary_transactions[task] = self._ordinary_transactions.get(task, 0) + 1
        try:
            yield None  # Preserve the fake's existing no-op transaction behavior.
        finally:
            self._ordinary_transactions[task] -= 1
            if not self._ordinary_transactions[task]:
                del self._ordinary_transactions[task]

    async def initialize(self) -> None:
        return

    async def aclose(self) -> None:
        return

    async def ping(self) -> None:
        """In-memory backend: always answers. Tests that need a dead
        database replace this on the instance (see tests/api/test_health.py)."""

    async def get_system_state(self) -> Any:
        from primer.model.system_state import SystemState
        return SystemState(
            bootstrap_completed_at=self._bootstrap_completed_at,
            schema_version=self._schema_version,
            last_migration_at=self._last_migration_at,
            session_secret=getattr(self, "_session_secret", None),
            sso_jit_enabled=getattr(self, "_sso_jit_enabled", False),
            sso_default_access=getattr(self, "_sso_default_access", None),
            default_agent_id=getattr(self, "_default_agent_id", None),
            default_workspace_id=getattr(self, "_default_workspace_id", None),
        )

    async def set_default_agent_id(self, agent_id: str | None) -> None:
        self._default_agent_id = agent_id

    async def set_default_workspace_id(self, workspace_id: str | None) -> None:
        self._default_workspace_id = workspace_id

    async def set_bootstrap_completed(self, ts: datetime) -> None:
        self._bootstrap_completed_at = ts

    @asynccontextmanager
    async def migration_lock(self):
        # Serialize like the real backends (Postgres advisory lock / SQLite
        # sidecar flock): one holder at a time, so a concurrent first
        # registration waits out the winner.
        async with self._migration_lock:
            yield

    async def set_schema_version(
        self, version: int, *, migrated_at: datetime | None = None,
    ) -> None:
        self._schema_version = max(self._schema_version, version)
        self._last_migration_at = migrated_at or datetime.now(UTC)

    async def set_session_secret(self, secret: str) -> None:
        if getattr(self, "_session_secret", None) is None:
            self._session_secret = secret

    async def set_sso_jit_enabled(self, enabled: bool) -> None:
        self._sso_jit_enabled = enabled

    async def set_sso_default_access(self, access: str | None) -> None:
        self._sso_default_access = access


@pytest.fixture(autouse=True)
def _secret_registry_isolation():
    """The secret redaction registry is process-wide; every test starts with
    it empty and ends with it empty (fix round 1, C-1)."""
    _secret_registry.reset()
    yield
    _secret_registry.reset()


@pytest.fixture(autouse=True)
def _confine_policy_isolation():
    """The boot-time sandbox policy is a process-wide singleton: the real
    lifespan installs it once at boot and nothing tears it down, so a test
    that runs the lifespan (or calls configure_confine_policy directly)
    would leave it set, and a later local-exec test on the same xdist
    worker runs confined against a policy it never set up (an interpreter
    under the user home dies in the sandbox's home deny). Snapshot and
    restore the singleton around every test, as the secret registry
    fixture does for its singleton."""
    import primer.workspace.local.confine as _confine

    saved = _confine._POLICY
    try:
        yield
    finally:
        _confine._POLICY = saved


@pytest.fixture
def confined_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that confines the code of a Python tool, whatever the one under the tests can do."""
    monkeypatch.setattr("primer.toolset.python_runner.runners.confines_tools", lambda: True)


@pytest.fixture
def fake_storage_provider() -> _FakeStorageProvider:
    return _FakeStorageProvider()


@pytest.fixture
def fake_provider_registry(
    fake_storage_provider: _FakeStorageProvider,
) -> Any:
    """Minimal ProviderRegistry shim for tests outside tests/api/.

    The llm_factory and other factories are stubs; tests that need a
    real LLM should monkey-patch ``registry.get_llm`` directly (the
    ``deps`` fixture in tests/chat/test_dispatch.py does this).
    """
    from primer.api.registries import ProviderRegistry

    return ProviderRegistry(
        fake_storage_provider,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),  # type: ignore[arg-type]
        embedder_factory=lambda p: object(),  # type: ignore[arg-type]
        cross_encoder_factory=lambda p: object(),  # type: ignore[arg-type]
        toolset_factory=lambda p: object(),  # type: ignore[arg-type]
    )


class _FakeLLM:
    """Minimal fake LLM for worker/chat integration tests.

    Yields a single TextDelta + Done so the chat runner completes
    cleanly without a real Anthropic endpoint.
    """

    def __init__(self, reply_text: str = "ok") -> None:
        self._reply_text = reply_text
        self._stream_factory = None  # optional: callable returning an async iterator
        self.calls: list[dict[str, Any]] = []
        self.count_calls: list[dict[str, Any]] = []
        self.count_tokens_result: int | BaseException | None = None

    async def list_models(self):
        return ["m"]

    async def count_tokens(
        self, *, model: str, messages: Any, tools: Any = None,
    ) -> int:
        """Scriptable counter: set ``count_tokens_result`` to an int, or to an
        exception instance to raise it. The default is the character heuristic,
        so a fake that is not told otherwise still behaves like a counter."""
        from primer.llm._tokenizer.char_fallback import count_tokens_char_fallback

        self.count_calls.append({"model": model, "messages": list(messages), "tools": tools})
        result = self.count_tokens_result
        if isinstance(result, BaseException):
            raise result
        if result is not None:
            return result
        return count_tokens_char_fallback(messages=messages, tools=tools)

    def stream(self, *, model: str, messages: Any, **kwargs: Any) -> Any:
        from primer.model.chat import Done, TextDelta

        self.calls.append({"model": model, "messages": list(messages), **kwargs})
        return self._stream_impl()

    async def _stream_impl(self) -> AsyncIterator[Any]:
        from primer.model.chat import Done, TextDelta

        if self._stream_factory is not None:
            async for ev in self._stream_factory():
                yield ev
            return
        yield TextDelta(text=self._reply_text, index=0)
        yield Done(stop_reason="stop", raw_reason="stop")

    async def aclose(self) -> None:
        return None


@pytest.fixture
def fake_llm() -> _FakeLLM:
    """Shared fake LLM visible to all test sub-packages."""
    return _FakeLLM()


@pytest.fixture(autouse=True)
def offline_tiktoken(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Serve tiktoken encodings from memory instead of loading real vocabularies.

    ROOT-level and autouse on purpose. It used to live in tests/llm/conftest.py,
    so a test anywhere else (tests/llm_adapters, tests/observability, ...) that
    reached the real loader passed on a developer machine with a warm cache and
    failed on a cold CI runner. A test cannot opt into correctness by living in the
    right directory.

    Counting normally goes through ``primer.llm._tokenizer._tiktoken_offline``,
    which reads a verified vocabulary file from the cache directory. Those
    files are ~5 MB, absent on a cold CI runner, and not what these tests are
    about. The seam ``_tiktoken_offline.load_encoding`` is therefore replaced
    by a real ``tiktoken.Encoding`` over a byte-level vocabulary: the real
    class and ``encode_ordinary`` contract, a deterministic synthetic
    vocabulary (one token per UTF-8 byte). What this keeps testing is primer's
    own logic: which encoding a model name maps to, how messages and tools are
    serialised, the per-message overhead, and that adapters route
    ``count_tokens`` through it. What it deliberately does not test is tiktoken's
    real tokenisation, which is tiktoken's behaviour, not ours.

    A test of the loader itself marks ``@pytest.mark.real_tiktoken_loader`` to
    opt out and exercise the real code (against files it builds in ``tmp_path``).

    Returns the encoding names requested, in order, so a test can assert the
    selection (e.g. gpt-4 -> cl100k_base) rather than only "n > 0".
    """
    requested: list[str] = []
    if request.node.get_closest_marker("real_tiktoken_loader"):
        return requested

    import tiktoken

    from primer.llm._tokenizer import _tiktoken_offline

    def _load_encoding(name: str, **_kwargs) -> tiktoken.Encoding:
        requested.append(name)
        return tiktoken.Encoding(
            name=f"offline-{name}",
            pat_str=r"(?s:.)",
            mergeable_ranks={bytes([i]): i for i in range(256)},
            special_tokens={},
        )

    monkeypatch.setattr(_tiktoken_offline, "load_encoding", _load_encoding)
    return requested


@pytest.fixture(autouse=True)
def _no_swallowed_counter_bugs(request: pytest.FixtureRequest):
    """Fail any test during which a token counter raised an UNEXPECTED error.

    ``primer.llm.counting.count_prompt_tokens`` never raises: it turns a
    counter failure into a labelled estimate. For the failures it expects
    (unavailable vocabulary, timeout, provider error) that is the point. For
    anything else (an AttributeError, a TypeError) it logs an ERROR and counts
    ``fallback_bug``, because a catch-all that quietly estimated would hide a
    programming error behind a plausible number. This turns that count into a
    test failure; a test that provokes one on purpose opts out with
    ``@pytest.mark.allow_fallback_bug``.
    """
    import sys

    def count() -> int:
        module = sys.modules.get("primer.llm.counting")
        return module.fallback_bug_count() if module is not None else 0

    before = count()
    yield
    if request.node.get_closest_marker("allow_fallback_bug"):
        return
    assert count() == before, (
        "a token counter raised an unexpected error and was swallowed into an "
        "estimate (outcome=fallback_bug); see the ERROR log. Fix the counter, or "
        "mark a test that provokes this deliberately with allow_fallback_bug."
    )


@pytest.fixture
async def async_closers():
    """An ``AsyncExitStack`` unwound at teardown, for a helper that opens a provider the test cannot get through a fixture:
    ``async_closers.push_async_callback(provider.aclose)`` right after ``await provider.initialize()``."""
    async with AsyncExitStack() as stack:
        yield stack


@pytest.fixture(autouse=True)
def _forget_routed_channel_events():
    """Clear the channel router's process-wide set of routed events after each test.

    Production never sees one provider message id twice except as a redelivery; tests reuse ids like ``ev-1`` across
    tests, so a test must not inherit what an earlier one routed.
    """
    yield
    import sys

    module = sys.modules.get("primer.channel.event_dispatch")
    if module is not None:
        module._SEEN_EVENTS.clear()


@pytest.fixture(autouse=True)
def _no_unclosed_sqlite_providers(request: pytest.FixtureRequest):
    """Fail the test that leaves a ``SqliteStorageProvider`` open, and close it.

    An unclosed aiosqlite connection is finished by the garbage collector inside
    whichever test happens to be running, where its worker thread dies with
    ``RuntimeError: Event loop is closed`` and the warning lands on the wrong
    test; one still referenced at exit keeps the pytest process from exiting.
    Build the provider in a fixture that yields and awaits ``aclose()``, or close
    it in a ``finally``. See ``tests/_support/sqlite_guard.py``.
    """
    from tests._support.sqlite_guard import OpenSqliteProviders

    # Its own MonkeyPatch, not the test's: a test that calls ``monkeypatch.undo()`` would otherwise unhook the guard and have its
    # ``aclose()`` go unseen.
    with pytest.MonkeyPatch.context() as guard_patches:
        open_providers = OpenSqliteProviders(guard_patches, test_file=request.node.path)
        yield
        leaked = open_providers.close_leaked()
    if leaked:
        pytest.fail(
            f"{request.node.nodeid} left {len(leaked)} SqliteStorageProvider(s) open (initialize() called at: {'; '.join(leaked)}). "
            "Close it: build it in a fixture that yields and awaits aclose(), or close it in a finally. "
            "Left open, the garbage collector finishes it inside some later test, whose run then reports "
            "'Event loop is closed' from the connection's worker thread."
            + ("" if open_providers.close_finished else " The guard's own close did NOT finish in time, so the connection's worker thread may still be running."),
            pytrace=False,
        )


# ---------------------------------------------------------------------------
# Subdirectory conftest fixtures in any order of file arguments (pytest 9.1.x)
# ---------------------------------------------------------------------------
#
# pytest 9.1 binds a conftest's fixtures to the Directory NODE that first collects the conftest's directory, once.
# A file argument directly inside an already-collected directory (``tests/test_provider.py`` after
# ``tests/api/a.py``) makes Session.collect re-collect that directory without its cache ("files given directly
# multiple times are not deduplicated"), which builds NEW child Package/Dir nodes. Every later argument under them
# (``tests/api/b.py``) is collected under a node the subdirectory conftest was never parsed for: its fixtures are
# missing ("fixture 'client' not found") and its autouse fixtures silently do not run (tests/llm's
# ``no_real_network`` guard). Upstream: pytest-dev/pytest#14964, fixed on main by #14635 and backported by #14968,
# in no release up to 9.1.1. This is that fix, applied from here: a re-collected directory hands back the child
# Directory nodes it produced the first time, so the fixtures bound to them still match; Module nodes stay fresh,
# as upstream keeps them. With a pytest that carries the fix the children are already those objects and this is a
# no-op; drop it then. Pinned by tests/tooling/test_collection_order.py.

_FIRST_DIRECTORY_CHILDREN = pytest.StashKey[dict[Path, pytest.Directory]]()


@pytest.hookimpl(wrapper=True, specname="pytest_make_collect_report")
def pytest_make_collect_report_reuses_directory_nodes(collector: pytest.Collector):
    rep = yield
    if isinstance(collector, pytest.Directory) and rep.passed:
        first = collector.stash.setdefault(_FIRST_DIRECTORY_CHILDREN, {})
        rep.result = [
            first.setdefault(child.path, child) if isinstance(child, pytest.Directory) else child
            for child in rep.result
        ]
    return rep


# ---------------------------------------------------------------------------
# Postgres lane anti-silent-skip guard (see tests/pg_gate.py)
# ---------------------------------------------------------------------------
#
# The live-Postgres suites skip when no database is configured. That is right
# on a laptop and wrong in the CI lane built to run them: a lane that goes
# green while skipping everything is worse than no lane. With
# PRIMER_REQUIRE_POSTGRES_TESTS=1:
#   * the run refuses to start without the gate URL;
#   * a Postgres-gated test (marked ``postgres``, or skipped with the gate's
#     reason prefix) that SKIPS is turned into a failure naming it;
#   * a gated module that is SKIPPED AT COLLECTION (a module-level
#     pytest.skip / importorskip) under the lane's directories fails the run
#     too: a skip at that stage produces no test reports for the hooks above
#     to see, so without this a whole file could vanish and the lane stay green;
#   * a run in which no gated test passed at all fails the session. The lane
#     runs each suite as its own pytest process, so this applies per suite.

from tests.pg_gate import (  # noqa: E402
    CANONICAL_ENV,
    GATE_REASON_PREFIX,
    LANE_DIRS,
    REQUIRE_ENV,
    postgres_required,
    postgres_url,
)

_pg_gated_passed = 0


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "postgres: needs a live Postgres (gate: PRIMER_TEST_POSTGRES_URL); "
        "fails instead of skipping when PRIMER_REQUIRE_POSTGRES_TESTS=1",
    )
    if postgres_required() and postgres_url() is None:
        raise pytest.UsageError(
            f"{REQUIRE_ENV}=1 but {CANONICAL_ENV} is not set: this run would "
            "skip every Postgres test and still report success"
        )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    if not postgres_required():
        return
    rep = outcome.get_result()
    if not rep.skipped or hasattr(rep, "wasxfail"):
        return
    detail = str(rep.longrepr)
    if item.get_closest_marker("postgres") is not None or GATE_REASON_PREFIX in detail:
        rep.outcome = "failed"
        rep.longrepr = (
            f"{REQUIRE_ENV}=1: Postgres-gated test was SKIPPED instead of run "
            f"({detail}). A required Postgres lane must execute it."
        )


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector):
    outcome = yield
    if not postgres_required():
        return
    rep = outcome.get_result()
    if rep.skipped and rep.nodeid.startswith(tuple(f"{d}/" for d in LANE_DIRS)):
        rep.outcome = "failed"
        rep.longrepr = (
            f"{REQUIRE_ENV}=1: {rep.nodeid} was SKIPPED at collection "
            f"({rep.longrepr}). A module under a Postgres lane directory must "
            "be collected and run, not skipped away."
        )


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    global _pg_gated_passed
    if (
        postgres_required()
        and report.when == "call"
        and report.passed
        and "postgres" in report.keywords
    ):
        _pg_gated_passed += 1


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    if postgres_required():
        terminalreporter.write_line(
            f"postgres lane: {_pg_gated_passed} Postgres-gated test(s) passed "
            f"({REQUIRE_ENV}=1)"
        )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if (
        postgres_required()
        and not hasattr(session.config, "workerinput")
        and not session.config.option.collectonly
        and _pg_gated_passed == 0
        and exitstatus == 0
    ):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(
            f"\n{REQUIRE_ENV}=1 but no Postgres-gated test passed: the lane "
            "ran nothing it exists to run"
        )


__all__ = [
    "_FakeStorageProvider",
    "_FakeLLM",
    "_InMemoryStorage",
]


@pytest.fixture(autouse=True)
def _forget_embedder_dimensions():
    """The indexing code caches an embedder's vector width per (collection, embedder, model); tests reuse those names with different widths."""
    from primer.knowledge.indexing import forget_dimensions

    forget_dimensions()
    yield
    forget_dimensions()


@pytest.fixture(autouse=True)
def _verify_session_log_reads(monkeypatch):
    """Every cached read of a session's messages.jsonl is compared with a
    full parse: a mismatch fails the test that caused it."""
    monkeypatch.setenv("PRIMER_SESSION_LOG_VERIFY_READS", "1")
