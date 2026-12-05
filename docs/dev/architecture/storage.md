# Storage

## 1. Purpose

The storage layer is how Primer persists every addressable entity (providers, agents, graphs, collections, documents, sessions, channels, triggers, API tokens, turn-log records, ...) behind a single backend-agnostic interface. Two ABCs define the contract: `StorageProvider` (`primer/int/storage_provider.py`) owns the shared backend state (connection pool or single embedded connection, schema setup) and hands out model-bound `Storage[ModelT]` handles; `Storage[ModelT]` (`primer/int/storage.py`) is the generic CRUD-plus-search surface for one Pydantic model type. Callers receive a concrete `Storage[Document]` or `Storage[Agent]` from `provider.get_storage(model_class)` and operate on it without knowing whether Postgres or SQLite is on the other side.

Two backends implement the contract: `PostgresStorageProvider` (`primer/storage/postgres.py`, asyncpg pool over JSONB tables with targeted expression indexes) and `SqliteStorageProvider` (`primer/storage/sqlite.py`, a single embedded aiosqlite connection over JSON-as-TEXT tables). `StorageProviderFactory.create` (`primer/storage/factory.py`) dispatches on a discriminated `StorageProviderConfig`. SQLite is the zero-config default for clone-and-run; Postgres is the production path that also unlocks cross-process workers, the Postgres scheduler, and the Postgres coordinator. Predicate translation, cursor encoding, and the type-safe `Q[ModelT]` query builder are shared utilities layered on top.

This document covers the two ABCs, the two backend implementations, the predicate and pagination model that `find` consumes, the `Q` builder, and the wiring from `AppConfig` through the factory into the lifespan. Higher-level concerns that sit on top of storage (the claim engine's `leases` table, first-boot auto-bootstrap, the CRUD router factory, the semantic-search vector store) have their own docs and are cross-linked rather than re-described here.

## 2. Visual overview

`StorageProvider` is the factory ABC; `Storage[ModelT]` is the per-model handle. Each backend ships both halves as a pair.

```mermaid
classDiagram
    class StorageProvider {
        <<abstract>>
        +initialize() None
        +aclose() None
        +get_storage(model_class) Storage~ModelT~
        +get_system_state() SystemState
        +set_bootstrap_completed(ts) None
        +set_session_secret(secret) None
    }
    class Storage~ModelT~ {
        <<abstract>>
        +get(id) ModelT | None
        +create(entity) ModelT
        +update(entity) ModelT
        +delete(id) None
        +list(page, order_by) PageResponse
        +find(predicate, page, order_by) PageResponse
    }
    class PostgresStorageProvider {
        +pool asyncpg.Pool
        +schema str
    }
    class SqliteStorageProvider {
        +connection aiosqlite.Connection
    }
    class PostgresStorage~ModelT~
    class SqliteStorage~ModelT~

    StorageProvider <|-- PostgresStorageProvider
    StorageProvider <|-- SqliteStorageProvider
    Storage~ModelT~ <|-- PostgresStorage~ModelT~
    Storage~ModelT~ <|-- SqliteStorage~ModelT~
    PostgresStorageProvider ..> PostgresStorage~ModelT~ : get_storage()
    SqliteStorageProvider ..> SqliteStorage~ModelT~ : get_storage()
    StorageProvider <.. StorageProviderFactory : create()
```

A provider is constructed once per process at lifespan start, `initialize`-d, then queried for one `Storage` handle per model class. The provider caches handles by model class, so repeated `get_storage(Document)` calls return the same instance sharing the pool. Neither backend eagerly creates per-model tables; DDL runs lazily on first use of each handle.

`Identifiable` also provides one model-level storage-only serialization seam. A
model may name fields in `_storage_only_fields` and mark those Pydantic fields
`exclude=True`: ordinary `model_dump`, REST responses and serialization schemas
omit them, while `dump_for_storage` adds their typed JSON values back under the
same storage context used for secrets and masked URLs. Storage backends do not
special-case model classes. The session responder ledger is the first consumer.
Its S3a reservation helper replaces the whole bounded current-epoch map through
`patch_if`, guarded by the current scalar epoch/sequence/version plus the
caller's scalar lifecycle, binding and park occurrence generations. A refused
write re-reads and retries from the winning map, so concurrent additions are
not lost; pause/cancel/interrupt flags and their stored timestamps plus
`last_seq` are in the fence, and no container value appears in `where`.
S3b uses the same scalar fence for epoch rotation and reservation projection:
rotation replaces the storage-only ledger envelope in one guarded patch, while
projection patches only `turn_person` and its four storage-only receipt fields.
S4.4a extends the same serialization seam with two optional typed contracts:
`WorkspaceSession.pending_responder_intent` and
`PendingSessionMessage.responder_proof`. They are persisted by
`dump_for_storage`, round-trip through generic storage and remain absent from
ordinary dumps and schemas. They define no writer or lifecycle behavior yet;
missing fields on older rows mean no authenticated responder proof.

## 3. Public surface

`StorageProvider` (`primer/int/storage_provider.py`) exposes:

- `initialize()` opens the pool or embedded connection and runs one-time schema setup. Idempotent; must be awaited before any handle is used.
- `aclose()` tears the backend down. Idempotent on a never-initialised or already-closed provider.
- `get_storage(model_class)` returns a cached `Storage[ModelT]` handle. The handle shares the pool with siblings and does not eagerly create its table.
- `get_content_store()` returns the backend's `DocumentContentStore` (`primer/int/document_content.py`): the path-keyed store for user-document bodies that sits beside the JSONB entity tables. See section 5.
- `get_system_state()` returns the singleton `system_state` row (`primer/model/system_state.py`), guaranteed non-null because the row is inserted during `initialize`.
- `set_bootstrap_completed(ts)` stamps `bootstrap_completed_at` on the singleton row; consumed by first-boot auto-bootstrap.
- `set_session_secret(secret)` persists the cookie-signing HMAC secret on the singleton row so sessions survive restarts.
- `get_event_store()` returns the backend's `EventStore` (`primer/int/event_store.py`): the append-only platform event log. Both backends append a `<kind>.created` / `<kind>.updated` / `<kind>.deleted` row to it on every `Storage` write of a model with a registered event kind (`primer.events.registry.kind_for_model`). The store exposes append and ordered reads (`read_after`, `read_horizon`, `max_id`), per-subscriber cursors (`get_cursor`, `set_cursor`, their batched twins, `delete_cursor`, and `active_cursor_floor`), and `prune` for the retention sweeper.

The two concrete providers additionally expose `transaction()`, the backend-agnostic atomic-write entry point (it is intentionally a structural capability rather than a method on the `StorageProvider` ABC). The async context manager opens one transaction, using a pooled Postgres connection or the shared SQLite connection, and yields it so the caller threads it through the `conn` keyword of `Storage` and `DocumentContentStore` writes. It commits on clean exit and rolls back on any exception.

### Opt-in model row-locking transactions

`StorageProvider.locking_transaction(models=(ModelA, ModelB))` is a separate opt-in
capability. The default implementation and `Storage.get_for_update` refuse
unsupported backends. PostgreSQL, SQLite and the test fake implement it; no
legacy call opts in automatically. It prepares the declared model tables
and any registered CRUD event schema before opening the transaction, then yields
an opaque `conn` token bound to that provider, task, declared models and lifetime.
Pass it to every model read/write in the unit. Missing or foreign tokens,
undeclared models and nested units refuse before accessing the database. The
legacy `transaction()` API and its raw connection behavior remain separate.
A task created inside the unit inherits its context, not authority to use it:
its model operations and transaction entry refuse before database access, even
without a token. Do not await an inherited child to perform storage work. A
true independent peer must start outside that context (tests can explicitly use
`asyncio.create_task(..., context=contextvars.Context())`). Independent SQLite
readers retain the shared-connection visibility described below; this is not a
new reader-isolation guarantee.

`await rows.get_for_update(id, conn=conn)` reads a current row and locks it until
the unit commits or rolls back. PostgreSQL uses `SELECT ... FOR UPDATE`; SQLite
uses `BEGIN IMMEDIATE` and holds the shared writer guard for the whole unit; the
fake serializes model operations and restores its snapshot on rollback. SQLite
therefore excludes peer writers across the whole database, rather than one row.
Existing reads on its shared connection retain their existing visibility; this
API does not add independent reader snapshots. A missing row returns `None` and
promises no gap lock: a PostgreSQL peer may insert it. Use `create`'s conflict
result to arbitrate a missing id, never absence as proof of ownership.

Acquire new rows in ascending `(storage table name, id)` order, including writes
that implicitly lock a row. The token enforces this order, using Python string
ordering, across all declared models; already held rows may be revisited. A
missing or refused row is not recorded as held. This prevents opposing lock
orders among callers of this API, not arbitrary legacy SQL or external writers.
Declare all models up front, lock the rows needed for authorization and mutation,
and perform no external service, claim engine, another-connection or non-model
store I/O while holding these locks. Listing/search APIs do not accept `conn`
and are unavailable inside this unit. Keep transactions short; database lock
waits still follow backend timeouts, without a new application deadline.

A clean exit commits model changes and their CRUD events together. A body error
or cancellation rolls back. A storage-operation failure makes the unit
rollback-only even if user code catches it; a later clean exit then raises
`ConfigError` instead of committing partial work. Argument/ownership refusals
before any operation do not poison an otherwise valid unit; this includes
`get_for_update` id/order admission, just as for writes. Database, decoding and
CDC failures after operation entry still make the unit rollback-only, including
a `ConfigError` raised after SQL. SQLite drains queued
BEGIN/rollback/commit cleanup, despite repeated cancellation, before releasing
the shared writer guard. If rollback fails it closes and invalidates the
connection; discard that provider. PostgreSQL drains rollback and pool reset
before returning its connection. If cancellation first arrives during a clean
PostgreSQL pool release, cleanup still finishes, then cancellation propagates
(including an `asyncio.timeout` deadline). Cancellation during cleanup of an
already failed body or COMMIT preserves that earlier failure. Cleanup may wait
for the database/SQLite worker;
releasing early would let another writer use an uncertain transaction.

A failed or cancelled COMMIT has an **unknown outcome**, even when cleanup
finishes: it may already be durable. Re-read durable receipts/state to reconcile;
never interpret cancellation as proof of rollback or blindly replay side effects.
This primitive supplies neither cross-resource atomicity nor a durable recovery
protocol, priority scheduling, reserved provider capacity or caller authorization.

The opaque internal token also carries a default-false `rollback_complete`
receipt. Built-in providers confirm it only AFTER a body-triggered rollback and
all owner/lock or pool-release cleanup succeeds. It stays false for BEGIN,
COMMIT (including unknown outcomes), failed rollback/quarantine or failed
cleanup. Custom/unknown tokens are unconfirmed; bounded memory collision recovery accepts
only the built-in token after exit, owned by that same task. It is neither authorization nor
a commit/durability receipt and does not make an operation replayable. A caller
classifying a definite body failure for bounded recovery must independently
refuse newly requested cancellation, even if cleanup preserves the body error.
Existing exception precedence and ordinary transactions are unchanged.

### Guarded conditional deletion

`await rows.delete_if(id, where={"generation": [expected]}) -> bool` is an
internal, opt-in storage capability, not caller authorization. Unsupported
backends raise `NotImplementedError`; there is no read/check/unconditional-delete
fallback. PostgreSQL, SQLite and the test fake support it. Every guard must match
the current stored document. Guards use the same nonempty scalar or tuple-path
rules as `patch_if`: multiple allowed values, strict JSON boolean/number/string
types, null/absent leaves and old model defaults. Malformed guards raise
`PatchSpecError`. Use `raw_generation` to obtain canonical guard values.

With `conn` omitted and no existing transaction, the method opens a declared
`locking_transaction` and returns only after that unit exits. A compound call
must instead pass the active, current provider-issued token explicitly. The
token must match the task, provider, declared model and lifetime. Legacy
`transaction()` scopes, explicit raw connections and SQLite's untracked raw
transaction refuse before deletion SQL, including legacy scopes with omitted
`conn`. Existing APIs retain their old behavior. Arbitrary raw PostgreSQL work
on an undisclosed separate connection cannot be detected by this API; never
mix it into the unit.

The backend executes one guarded `DELETE ... RETURNING id`. A missing row or
mismatched guard returns `False`, emits no deletion event and does not poison
the unit. It records the attempted ordering high-water but grants no held-row
or gap-lock receipt. Exactly `True` records a held, revisitable key until unit
end. The registered `<kind>.deleted` event, its acting-person attribution and
id-only payload are written on the same owner connection. Preparation of model
and event tables happens before locks. No per-operation savepoint permits a
caller to recover and commit after an entered-operation failure.

Caught cancellation, database or CDC failure makes the entire locking unit
rollback-only, including its prior model writes and events. Queued cleanup must
finish before a peer writer proceeds; failed SQLite rollback invalidates the
connection. PostgreSQL keeps the delivered cleanup error precedence: a failing
pool release can surface its own exception with the original failure chained.
A failed or cancelled COMMIT still has an unknown outcome: deletion and CDC can
both be durable even when the call raises. Reconcile durable state and audit;
do not treat an exception as `False`, absence as attribution, or retry effects
blindly. The operation adds no durable recovery, scheduling or reservation
policy. Perform no external, claim-engine, other-connection or non-model-store
I/O under the token.

The fake stages token-owned deletion events until a successful unit exit and
serializes independent event appends behind that unit, so rolled-back events
cannot erase unrelated events or publish their IDs out of order. Its ordinary
model CRUD and no-op legacy transaction behavior remain unchanged.
Fake event appends and ID reservations require either the current owner token
under its held guard or a standalone append that acquires that guard. These are
internal lifecycle checks, not caller authorization. Publication is a separate
commit phase. Its synchronous fake publisher is guarded: on publication/ack
failure, both internal model/event snapshots are restored, but no body-rollback
receipt is issued. Reserved event IDs are not rewound or reused. Independent
appends wait through publication/restoration and keep their events and IDs.
A guard-exit failure after successful publication can leave both rows/events
committed; receipt stays false and callers must reconcile rather than retry.

### Model operations

`Storage[ModelT]` (`primer/int/storage.py`, `ModelT` bound to `Identifiable`) exposes these operations:

- `get(id)` returns the entity or `None` if missing; backend errors propagate rather than collapsing to `None`.
- `create(entity)` inserts and returns the stored entity; raises `ConflictError` on duplicate id.
- `update(entity)` replaces the row matching `entity.id`; raises `NotFoundError` if absent.
- `update_unless(entity, field=, forbidden=)` is `update` that the backend atomically skips when the row's CURRENT `field` already equals `forbidden`; returns `None` when skipped, raises `NotFoundError` if absent.
- `patch_if(id, patch, where=, set_paths=)` is the field-scoped compare-and-set, see below.
- `patch_if_or_current(id, patch, where=, set_paths=)` is `patch_if` that answers a rejected write with the row as it stands: `(written, None)` when applied, `(None, current)` when the guard refused (the backends hand back the row their rejection probe already read). Raises exactly what `patch_if` raises, `NotFoundError` for a missing row included.
- `delete_if(id, where=, conn=)` conditionally deletes using the opt-in unit above; returns a boolean.
- `delete(id)` removes by id; raises `NotFoundError` if absent (callers wanting idempotent semantics suppress it).
- `list(page, order_by)` paginated enumeration of every row.
- `count_by(field, values, predicate=None)` returns `{value: matching row count}` for each of `values` of a text `field` (values with no matching row are absent) in one grouped query on the SQL backends.
- `find_ids(predicate)` returns `(id, access)` for every row matching `predicate`, ordered by id, without decoding the rows: the two columns a sharing check needs; the backends answer it with one keyset-paged column select.
- `find(predicate, page, order_by)` paginated query filtered by a `Predicate` tree; `predicate=None` is equivalent to `list`. Raises `BadRequestError` when the predicate references an untranslatable field or an unsupported operand layout.

**A stored row that no longer decodes fails the read, and never names the stored value (ticket 01a1261f-07e0).** A backend decodes a row in `_from_row` (parse the JSON, then `model_validate` against the bound model). A row whose shape drifted (a schema change, a hand edit), or that holds JSON that is not an object, or invalid JSON, raises `primer.model.except_.RowDecodeError` from `get` / `list` / `find` and from the `create` / `update` / `update_unless` read-back of the row the write produced (a `PrimerError`: 500 `/errors/internal`). On `list` / `find` one undecodable row fails the whole page: the backend decodes the page before it returns it. The message names the model and the row id and never the stored values: pydantic's own text carries the input, and the input is the stored document (a Base URL with its password, a config with its key), so the same no-input rule the 422 handler applies to the caller's input applies here; the decode failure stays on `cause` for the server-side traceback. `patch_if` is the one operation that decodes through the raw path: there the unreadable document is the one the caller's own patch produced, and it is reported as the raw `pydantic.ValidationError`, as itself (see the `patch_if` paragraph). `primer/storage/references.py` recognizes `RowDecodeError` as a row decode failure: an undecodable graph row is a delete blocker (`UnreadableRow`), not a pass.

**`patch_if`** writes ONLY the fields the caller names, and only if the row's current document matches `where`, in one statement the database evaluates against the row's current version (no read-modify-write). A whole-document `update` from a snapshot silently erases a concurrent writer's other fields (a cancel flag, a human reply accumulated into a nested map); `patch_if` cannot. `patch` is a shallow top-level merge. `set_paths` maps tuple paths to values (`("parked_state", "resume_event_payloads", key) -> {...}`) and sets nested leaves after the patch: every parent is first ensured to be an object, shallowest first (an absent, null or scalar parent is replaced by `{}`, because `jsonb_set` and `json_set` silently do nothing under a non-container), so sibling keys written by others survive. Paths are at most four deep, a spec may name at most 32 patch keys, 16 leaves and 4 distinct parent objects (each parent is repeated three times in the compiled expression, so statement size grows as 3^parents), and path elements and patch keys may not contain a quote, a backslash or a control character (rejected with `PatchSpecError`, a `ValueError` subclass importable as `primer.storage.PatchSpecError`, on every backend before any SQL, so the backends stay identical; Postgres binds paths as `text[]`, SQLite quotes keys inside a `$` path). A key that can be arbitrary text (a graph node id, a provider `tool_call_id`) goes through `primer.session.yields.leaf_key_for` before it is used as a path element: it percent-encodes exactly `%`, `"`, `\` and the characters below U+0020 (injectively, so `a"b` and the literal `a%22b` stay two keys) and returns every other key unchanged; a surrogate code point is still refused, nothing can store it. A string that cannot be UTF-8 encoded (a surrogate code point, alone or half of a split pair) anywhere in a spec, in a key, a patch value or a `where` value, is rejected the same way: it would otherwise pass the JSON check and then fail as a backend error (differently per backend) or be silently stored. An array parent is replaced by `{}` like any other non-object, which destroys the array. `where` is required and non-empty, and maps top-level fields (never `id`, which is a column, not stored data) to a LIST of allowed values (a bare string is rejected: it would be read as its characters and never match): all fields must match, any listed value matches, and values are compared as typed JSON scalars with one rule on every backend (`True` is not `1` and not `"true"`; numbers compare by value, so `1` equals `1.0`); `None` matches an absent field or JSON null. On Postgres each list is a filter on the row, `(data -> field) = ANY(ARRAY(SELECT jsonb_array_elements($n)))`, never `IN (SELECT ...)`: the planner turns an `IN` sub-select into a semi-join, and when the `UPDATE` waits on a concurrent writer's row lock, the READ COMMITTED re-check after that writer commits (EvalPlanQual) compares the committed row with only the list element the first pass joined, so a row the other writer moved to ANOTHER allowed value would be refused (and `patch_if_checked` would count the refusal as drift). `ARRAY(...)` is computed once per statement and `= ANY` is the same jsonb equality, re-checked against the whole list. The comparison value for "the row I read" must come from `primer.storage.raw_generation(row, field)`, the canonical stored value (`dump_for_storage`), never from a re-formatted Python value, or the guard never matches. That holds because `patch_if` stores canonical values: the caller's JSON (`"5"` for an int field, a `+00:00` timestamp, a mixed-case value a validator lower-cases) is written first, the resulting document is validated, and every top-level field the patch touched is then rewritten to the model's own dump, in the same transaction under the row lock (a second statement, issued only when the stored form differs). A guard that names the DEFAULT of a field that cannot hold null also matches a document that lacks the key, which is how the model reads a row older than the field; a nullable field is compared as stored (there `None` already means a stored null, so a stale read of the default could otherwise be applied over a newer null), and a factory or secret default is never consulted. The consequence for a document OLDER than a nullable field whose default is not null (the model reads it as that default): a guard naming the default never matches it, `raw_generation` of such a row returns the default, and so a guard built from that read is refused for that row until the key is written; guard it with `None` (which matches the absent key) or on another field, and write the key. A patch or path root that is not a field of the model is a `PatchSpecError` (a typo would otherwise write a key nothing reads), unless the model allows extras, and so is a `set_paths` leaf the validated model does not carry (a typo under a typed sub-model would be reported written and dropped by the rewrite): the write rolls back, including every OTHER field the same call patched. So is a touched field whose canonical dump strict JSON cannot hold (the string `"nan"` written into a float field, which the model reads as NaN and the rewrite could not store): `validate_patch` only sees the caller's raw JSON, so `canonical_fixup` runs the same JSON check on each value it is about to write and refuses it, naming the field and not echoing the value, instead of letting the driver fail with a backend error. The refusals that are about a supplied VALUE rather than the spec's shape (a value strict JSON cannot hold, a string or key that cannot be UTF-8 encoded, a canonical value that is one of those) raise `PatchValueError`, a `PatchSpecError` subclass importable as `primer.storage.PatchValueError`, so a caller writing values it was handed (the tool-call claim adapter) can tell an unstorable value from its own malformed spec. The backends re-raise `PatchSpecError` (and so `PatchValueError`) and a pydantic `ValidationError` as themselves; any other `ValueError` raised under the write (a corrupt stored document, a driver quirk) is wrapped as a backend failure, not reported as the caller's mistake. The rewrite replaces a touched top-level field wholesale with its canonical dump (so a typed sub-model drops keys it ignores), and treats `5` and `5.0` as different spellings. A field a validator DERIVES from its input (a lower-cased `tag`) is rewritten to the derived form like any touched field, so `raw_generation` returns the derived value; a model built with `model_copy(update=...)` runs no validators, so a value set that way and written with a whole-document `update` is stored as given and can differ from what the next read validates (`tag="MiXeD"` is stored as `"MiXeD"` and reads back as `"mixed"`). A guard built from that read (`"mixed"`) is then refused for ever, because the database compares the stored `"MiXeD"`, so a fresh read is not the remedy. Validate before writing instead (for example `Model.model_validate(copy.model_dump())`, so the stored value is the one a later read returns), or repair a row already written that way with a `patch_if` that names the field and is guarded on another field (the rewrite stores the derived form). A key the model ignores survives a patch (the patch is applied to the stored document) and is dropped by a whole-document `update`, which re-dumps the model. What a guard cannot know is a document that was written in a non-canonical form by something other than this layer (direct SQL, an older build that dumped a timestamp as `+00:00`): that guard is refused for ever, which is what the tripwire below is for. The document the write produces is validated against the model BEFORE it commits on both backends: a patch that leaves the row unreadable raises `ValidationError` and rolls back instead of poisoning every later read. It returns the stored entity when applied, `None` when `where` rejected it, and raises `NotFoundError` when the row does not exist ("someone else won" and "the row is gone" need different handling). A model with a registered event kind appends the same `<kind>.updated` event as `update`, with the new document as payload. `primer.storage.cas.patch_if_checked` adds a drift tripwire: after a rejection it re-reads the row and evaluates the same `where` in Python; if the fresh row still satisfies it, the refusal was a serialization disagreement rather than a race, which logs ERROR (naming the guarded fields, never their values) and increments `storage_cas_drift_total{model}` (the return value stays `None`). A single concurrent write that moves the row into the allowed set between the rejection and the re-read can raise a false alarm; it only catches over-rejection.

Pagination is bidirectional and discriminated on a `kind` tag (`primer/model/storage.py`). A request is either `OffsetPage(offset, length)` or `CursorPage(cursor, length)`; the response shape mirrors the request (`OffsetPageResponse[ModelT]` with a `total` count, or `CursorPageResponse[ModelT]` with an opaque `next_cursor`). Both backends must support both styles. `length` is clamped to 1..200 at the model level. Ordering is a left-to-right list of `OrderBy(field, direction)`; cursor pagination requires a stable total ordering, so both backends append an implicit `id ASC` tiebreaker.

**A secret-bearing field is not queryable, and a cursor is bound to its request (ticket 01a1212a).** A row is stored with its secrets in clear (`dump_for_storage`) and served with them masked, so a predicate, an `order_by` key or a cursor seek key, which every backend compares against the STORED document, would answer questions about the value a read hides: a `LIKE` prefix match, a sort, or a `>=` comparison on such a field is an oracle on the clear secret. `primer.storage.secret_fields.holds_secret(model, path)` classifies a (possibly dotted) field as secret-bearing when its type tree carries a masked type ANYWHERE, inside lists, dicts, nested models, unions and `Optional`: a pydantic secret (`SecretStr` / `SecretBytes` / `Secret[...]`), a URL whose serializer masks the password of its userinfo, a `@field_serializer`, or a self-serializing model. The whole field is compared as one JSON value, so a secret nested below a plain top-level field (a `list[FileMount]` whose source URL is masked, a `dict[str, SecretStr]`) taints the field above it. `refuse_secret_fields(model, predicate=, order_by=)` is called by the REST list / find routes and by the system and workspaces list / find tools before they query (it raises `ValidationError`, which the REST surface answers 422 and the tools report as `type=validation-error`); both backend field renderers (`_render_field_expr` in `primer/storage/_predicate.py` and `primer/storage/_sqlite_predicate.py`) call `refuse_secret_path` as the backstop, so no internal caller can reach the stored document through a secret path either. The opaque cursor (`primer/storage/_cursor.py`) carries only the SERVED values of the keys the request sorts by plus the `id` tiebreaker, never the storage form (a client can decode it); `_decode_cursor_for(cursor, order_by, model)` accepts a cursor only when its keys are exactly the ones `_encode_cursor_for` would emit for THIS request's `order_by` (the same fields, in the same order and directions, then `id`), each a JSON scalar. The value is also checked against the key's declared type, for the plain types only: a `bool`, `int` or `float` field takes that type (an `Optional` of one counts), a `str`, `str`-enum, date or time field takes a string, and every `id` key (the tiebreaker and an explicit `id` sort key) takes a string. Any other key, an extra or missing key, a wrong direction, a key that names another field, or a value of the wrong type for a checked key is refused as a bad cursor (`BadRequestError`, a 400), where a mistyped value would otherwise bind against the backend's typed column expression and answer a 5xx on Postgres (and silently no rows on SQLite). The check does not cover every key: a `Literal`, an `Optional[Annotated[int, ...]]` (such as `PositiveInt | None`), a union or a dotted path falls back to any scalar, and on Postgres a non-string value on such a key still answers a 502. That gap, and the same 502 through a predicate value, is ticket 01a125c7-d883-7753-a93e-4c0967ca733c; the Postgres text comparison of `Optional[PositiveInt]` keys is ticket 01a125c7-e8c5-7d12-a4fe-30ca0c2e989c. A checked key can still answer a 502 for a value its type allows but the backend cannot bind: an integer outside the 64-bit range, or a string (on any key that takes one, the `id` keys included) holding a lone surrogate (both backends) or a NUL (Postgres); that is ticket 01a125c7-d883-7753-a93e-4c0967ca733c too. This closes the forged-cursor seek (a client-chosen key would be a search on a field the client never sorted by) and removes the masked-vs-stored seek mismatch (a secret can no longer be an `order_by` key, so a cursor never carries one, and every allowed key's served and stored forms are equal).

The predicate language (`primer/model/storage.py`) is a strictly binary expression tree of `Predicate` nodes whose operands are `Predicate`, `FieldRef`, or `Value` (discriminated on `kind`, so Pydantic parses an operand from an untyped dict without ambiguity). `Op` covers comparison (`EQ`, `NE`, `LIKE`, `ILIKE`, `GT`, `LT`, `GE`, `LE`), set membership (`IN`), array membership (`CONTAINS`), null checks (`IS_NULL`, `IS_NOT_NULL`), and logical joins (`AND`, `OR`). `Value` is constrained to JSON-compatible scalars (or a list of scalars for `IN`) so the tree round-trips losslessly through any wire format. `ILIKE` is the case-insensitive `LIKE` (the backends render it with an explicit escape clause); `CONTAINS` tests whether a JSON array field holds a scalar (Postgres `jsonb ?`, SQLite `json_each`). `IdsOf` is a `Value` subclass the SERVER builds for an `IN` semi-join: `field IN IdsOf(model, where)` renders as `field IN (SELECT id FROM <model's table> WHERE <where>)`, so the id set never leaves the database (for example "the sessions whose binding agent is in this readable set"). It is not a wire operand: the `Operand` union carries no tag for it, so no request body can build one. Its `value` is always the empty list, so an evaluator that does not know it reads `field IN ()` and matches nothing (fail closed); the SQL backends render the subquery and say so with the `Storage.supports_ids_of` capability flag.

`Q[ModelT]` (`primer/storage/q.py`) is the type-safe builder for assembling a `Predicate`. It validates every field name against `model_cls.model_fields` at `where` / `where_in` / `where_null` / `where_not_null` / `where_op` call time (raising `KeyError` on an unknown field), supports dotted JSONB paths whose top segment must exist on the model and whose subsequent segments must match `^[A-Za-z_][A-Za-z0-9_]*$` (`ValueError` otherwise), folds multiple clauses into a left-leaning AND tree via `build()`, and offers a `Q.or_(*qs)` classmethod that requires at least two `Q` instances sharing the same `model_cls`. `Q` is purely additive: hand-written `Predicate` construction still works for the rare dynamic-field-name case, but `Q` makes the field-name injection vector structurally impossible for its callers.

## 4. How to add a new implementation

A new backend (for example MongoDB) ships two classes plus a factory branch:

1. Subclass `StorageProvider` (`primer/int/storage_provider.py`). Implement its fourteen abstract operations: the five lifecycle/store operations `initialize` (open the pool, run eager schema setup, create the `system_state` singleton row), `aclose`, `get_storage` (construct and cache a per-model handle), `get_content_store` (the document content-store handle) and `get_event_store` (the platform event-log store); the eight singleton-row state operations `get_system_state`, `set_default_agent_id`, `set_default_workspace_id`, `set_bootstrap_completed`, `set_schema_version`, `set_session_secret`, `set_sso_jit_enabled` and `set_sso_default_access`; and the cross-process `migration_lock` that guards the migration chain stamping `schema_version` (the concrete `ping` defaults to `get_system_state`, so it needs no override).
2. Subclass `Storage[ModelT]`. Implement the eight abstract operations (`get`, `create`, `update`, `update_unless`, `patch_if`, `delete`, `list`, `find`). Derive the table/collection name with the shared rule (see section 5), serialise via `dump_for_storage` so `SecretStr` fields round-trip as plaintext rather than the masked default, and translate `Predicate` trees and `OrderBy` lists into the backend's native query shape while preserving the same logical semantics.
3. Reuse the shared cursor helpers (`primer/storage/_cursor.py`): `_encode_cursor_for(entity, order_by)` and `_decode_cursor(cursor)` produce and parse the opaque base64-JSON payload; only the keyset-seek `WHERE` fragment that consumes the decoded keys is backend-specific.
4. Add a discriminated config arm. Extend `StorageProviderType` and the `StorageProviderConfig.config` union (`primer/model/provider.py`), and add a `model_validator` arm pairing the new provider discriminator to the new config class.
5. Add the dispatch branch in `StorageProviderFactory.create` (`primer/storage/factory.py`), importing the concrete provider lazily inside the branch so its dependency stays off the cold path of the other backends. Unknown provider values raise `ConfigError`.
6. Translate backend-native exceptions into the Primer domain exceptions (`ConflictError`, `NotFoundError`, `BadRequestError`, `ProviderError`, `ServerError`, `ConfigError`) the way `_wrap_sqlite_error` does for SQLite.

The contract test in `tests/storage/test_storage_contract.py` runs the same scenarios against every backend, so a new implementation gets parity coverage by being added to that harness.

## 5. Existing implementations

Two backends are live.

`PostgresStorageProvider` / `PostgresStorage` (`primer/storage/postgres.py`) own an asyncpg pool sized by `PoolConfig`. Each model lives in its own JSONB table: `id` (text) is hoisted out of the document to be the primary key, everything else lives under a `data` jsonb column, plus `created_at` / `updated_at` timestamps. A table has no whole-document GIN index: the predicate translator emits `data->>'field' = $1` and `data->'field' ? $1`, which a `jsonb_path_ops` GIN cannot serve, so older releases' `<table>_data_gin` only added a GIN entry per JSON leaf to every write. New tables are created without it. An existing table keeps its copy, on purpose: rolling back to an older release would rebuild a dropped one inside that release's request path under the 30 s command timeout. Once a deployment no longer needs to roll back past this release it may drop each one out of band with `DROP INDEX CONCURRENTLY "<table>_data_gin"`. `initialize` is the only eager DDL: it creates the schema, the coordinator `rate_limit_lease` and `leader_lease` tables, the claim-engine `leases` table (plus its two partial indexes `leases_unclaimed_by_kind` and `leases_expiry_by_kind`, and drops the legacy `leases_claim_order` index where an older build created it; the SQLite backend still creates `leases_claim_order`), and the `system_state` singleton; per-model tables defer to first handle use. The schema name comes from `PostgresConfig.db_schema` (named `db_schema` to avoid shadowing Pydantic's `BaseModel.schema()`), is sanitised against a safe-identifier regex, and isolates two deployments that share a cluster.

Fields queried on hot paths get dedicated expression indexes (the scalar
`data->>'field' = $1` equality fragments the predicate translator emits need
one). These live in the `_HOT_FIELD_INDEXES` registry in
`primer/storage/postgres.py`, keyed by table name. `_ensure_table` runs on a
handle's first use (one pass per handle: concurrent first requests share it).
For a table that does not exist yet it creates the table and its hot indexes
in one transaction (the table is empty, so the build is instant, and the
cold-start race handling in `primer/storage/_ddl.py` relies on the atomic
commit). For a table that already exists:

- a missing UNIQUE hot index is built inline, before the table counts as
  ensured, under `_INDEX_BUILD_TIMEOUT` (one hour, not the pool's 30 s command
  timeout), because a write that landed first could insert the duplicates the
  index exists to stop. The inline pass runs only when the index state fetched
  in the same pass shows a unique index missing or INVALID: when every unique
  index is already valid the pass takes no pool connection at all. After a
  `UniqueViolationError` the index state is re-read: present means a peer
  built it; absent means duplicate rows, which logs a WARNING naming the index
  and table and, for an index outside the duplicate-tolerant list below,
  raises `ProviderError` (the table stays unusable until the rows are
  resolved);
- a missing or INVALID non-unique hot index is built by a background task
  (`PostgresStorage._maintain_indexes`) with `CREATE INDEX CONCURRENTLY`
  outside any transaction, so writers are not blocked: single flight per handle
  (nothing starts when nothing is missing), at most two builds at once per
  provider, retried with backoff (30 s, 2 min, 10 min, 30 min) after a failure,
  and cancelled and awaited by `aclose`. A failed CONCURRENTLY build leaves an
  INVALID index; the next attempt drops it and rebuilds it, it is never counted
  as present.

Every pool acquire the ensure pass makes while holding the per-handle ensure
lock (the DDL pass, the inline unique pass and the trigram pass) is bounded by
the pool's `acquire_timeout`: asyncpg's `Pool.acquire` has no default timeout
of its own, so an unbounded wait under the lock would hang the process whenever
peers hold the pool's connections inside transactions and queue on the lock
(the cold-start herd). On timeout the pass raises a `ProviderError` naming the
table and releases the lock; the trigram pass, which is best-effort, instead
logs and continues. Since deferred X2.5 every pool primer builds is wrapped in
a `BoundedPool` (`primer/storage/_pg_pool.py`) that applies this same bound to
every `acquire()` that passes no explicit timeout - the ~90 unbounded call
sites (claim engine, scheduler, bus, vector store, startup phases) included -
and an acquire that outlasts the bound raises `TimeoutError`, so a saturated
pool surfaces instead of hanging a caller for good.

A release that adds a non-unique index to a large table therefore no longer
makes every request retry the build and fail: the table keeps working while the
index builds. The scalar and compound entries cover:

- bearer auth (`apitoken.token_hash`, UNIQUE), usernames (`user.username`,
  UNIQUE), artifact locations (`artifactlocation.provider_id`), and user
  identities (`provider_id` plus `subject`, UNIQUE, and `user_id`);
- session recovery, claiming and lists (`status`, `workspace_id`,
  `parent_session_id`, `last_worker_id`, the binding agent/graph ids,
  `turn_status`, `parked_status`, and the default `created_at DESC, id`
  ordering);
- inbound channel routing (`channel.provider_id` plus `external_id`),
  collection and trigger children (`document.collection_id`, `document`'s
  children walk on `collection_id` plus `parent_id`,
  `subscription.trigger_id`), webhook delivery recovery
  (`webhookdelivery.status`), and terminal delivery retention (a separate
  `completed_at`, `id` index, partial only on literal `completed_at IS NOT
  NULL`, so the parameterized status filter cannot prevent planner use and
  both terminal statuses share one chronological order; SQLite prefixes the
  otherwise-constant NULL-order expression emitted by its sorter);
- cross-workspace tool lists (`toolapprovalrecord.workspace_id` and
  `externaltoolcall.workspace_id`) and the UNIQUE
  `toolapprovalrecord.gate_event_key` that makes competing decision writes
  converge on one record.

The same registry carries GIN membership indexes over `access.members` on
the fifteen sharing-bearing tables: `agent`, `workspace`, `collection`,
`trigger`, `channel`, `graph`, `toolset`, `workspacetemplate`, and
the seven infrastructure tables (`modelprofile` plus the LLM, embedding,
cross-encoder, semantic-search, workspace and channel providers).

The one UNIQUE index that may meet dirty legacy rows
(`user_username_uniq`) is created under a savepoint; SQLite lists the same
one in `_DUP_TOLERANT_UNIQUE_INDEXES`. A database that already holds a
duplicate boots, logs a warning and runs without that index until an admin
repairs the rows and the process restarts. Beside those, `_TRIGRAM_FIELDS`
gives `modelprofile`, `agent` and `graph` a `pg_trgm` GIN over the
exact `ILIKE '%...%'` expression their router `?q=` search renders. A role
that may not create the extension gets one log line and the search stays a
scan; these indexes never fail a boot.

The expression indexes mirror the style of the `channelcorrelation` UNIQUE
index in `primer/channel/correlation.py` and use `CREATE INDEX IF NOT EXISTS`. The inline
build of a missing UNIQUE index on a large existing table takes a SHARE lock,
which blocks writers for the build's duration. To avoid that, pre-create it out
of band with `CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS` using the same name
and expression; boot then finds it present and does nothing.

Startup session recovery (`primer/api/app.py` lifespan) re-arms the claim engine from persisted `WorkspaceSession` rows after a restart. It uses `find()` with a `status IN (<every non-ENDED status>)` predicate (built via `Q`) rather than `list()`-ing every row and dropping ENDED in Python, so it never loads the full session history into memory at scale; the `sessions_status` index keeps that scan cheap. The IN-set is computed as "all statuses except `ENDED`" so a newly added live status is recovered (fail-safe) rather than silently skipped.

Both Postgres pools built from `PoolConfig` (this provider's and the pgvector provider's) turn on kernel TCP keepalive for every connection, through an asyncpg `init` hook in `primer/storage/_pg_pool.py`, because asyncpg has no keepalive option of its own. An idle connection sends no packets, and a LISTEN connection is idle for its whole life, so a peer that vanishes without a FIN or RST (a conntrack or NAT idle timeout, a network partition) would otherwise never be noticed: the socket never errors, asyncpg's termination listeners never fire, and whatever is parked on that connection stays deaf for good. The connection that dies is the one a NOTIFY was in flight on, which can be a user's cancel. With `tcp_keepalive_idle_seconds` / `tcp_keepalive_interval_seconds` / `tcp_keepalive_count` (defaults 60 / 10 / 3; an idle of 0 turns it off; bounded by the Linux limits, 32767 / 32767 / 127) the loss surfaces as an ordinary connection termination within `idle + interval * count` seconds, 90 by default. The probes also keep a conntrack or NAT entry alive, which matters behind kube-proxy (it expires idle entries after 24 hours). The hook reaches the socket through `Connection._transport`, a private asyncpg attribute, so it degrades with one warning per pool, never a failed pool creation, if the platform lacks the socket options or a future asyncpg moves it. Two tests make such an upgrade fail instead of silently turning keepalive off: a no-DB test in `tests/storage/test_pg_pool_keepalive.py` (it runs in CI) asserts that asyncpg's `Connection` still has the `_transport` slot and that the options land on a real TCP socket, and `tests/storage/test_postgres_tcp_keepalive_live.py` (it runs wherever a Postgres gate is set) reads them back from a connection out of a real pool. Keepalive cannot see a server process that is frozen while its kernel still answers; that case heals itself when the server resumes. `PoolConfig.max_lifetime` is accepted but NOT enforced: asyncpg has no maximum connection age, and an age limit could only ever recycle idle pooled connections (which `max_idle` already closes), never the LISTEN connections a worker holds checked out for its whole life. It is kept only so saved configs that set it still validate, and a non-default value logs one warning when the pool is created.

`SqliteStorageProvider` / `SqliteStorage` (`primer/storage/sqlite.py`) own a single `aiosqlite` connection (aiosqlite serialises every query through one background thread, so there is no pool). Tables are `id TEXT PRIMARY KEY, data TEXT NOT NULL` (JSON-encoded) plus text timestamps. `initialize` expands `~` in the path, `mkdir -p`s the parent, applies the `journal_mode` / `synchronous` / `busy_timeout` PRAGMAs plus `foreign_keys = ON`, and eagerly creates the `leases` table (plus its partial index), the `system_state` table, and the singleton row; a schema-evolution shim `PRAGMA table_info`s `system_state` and `ALTER TABLE ADD COLUMN session_secret` when missing. CRUD uses `RETURNING` for create/update and `cursor.rowcount` to raise `NotFoundError` on delete. `SqliteConfig` exposes `path`, `busy_timeout_ms` (5000), `synchronous` (`normal`), and `journal_mode` (`wal`); no pool knobs. `_wrap_sqlite_error` maps `IntegrityError` with `UNIQUE constraint failed` to `ConflictError`, other `IntegrityError` to `ProviderError`, `OperationalError` to `ServerError`, and `DatabaseError` / anything else to `ProviderError`.

Both backends share rules so an operator can swap providers without renaming anything:

- Table naming (`_table_name_for`) is the lowercased class name, with one special case: `Session` and `WorkspaceSession` both map to the `sessions` table (the Postgres scheduler hard-codes that name in its JOINs).
- Serialisation goes through `dump_for_storage` (`primer/model/common.py`), which dumps in JSON mode and then re-injects `SecretStr` plaintext so credentials round-trip instead of being written as the masked placeholder. A field that masks something else in the JSON-mode dump (a provider's Base URL, `MaskedUserinfoUrl`, or the `str` URL fields served masked, `MaskedUserinfoStr` and its `MaskedGitUrl` alias) reads the dump's `context`: `dump_for_storage` passes `STORAGE_DUMP_CONTEXT` and gets the real value, every other JSON dump gets the mask. Anything that fingerprints or compares a row must use this form.
- Predicate translation is split between two sibling translators: `_PredicateTranslator` (`primer/storage/_predicate.py`) emits `data->>'field'` with `$N` placeholders for Postgres; `_SqlitePredicateTranslator` (`primer/storage/_sqlite_predicate.py`) emits `json_extract(data, '$.field')` with `?` placeholders for SQLite. Both resolve field annotations to apply numeric casts (`::bigint` / `::double precision` versus `CAST(... AS INTEGER|REAL)`), short-circuit an empty `IN` list to a constant-false clause, and raise `BadRequestError` for a field absent on the model. The two translators are independent visitors with substantial overlap; this duplication is a known, accepted state held honest by the contract test.
- Order-by rendering (`render_order_by` / `render_order_by_sqlite`) always appends the implicit `id ASC` tiebreaker for deterministic cursor seeks.

### Data migrations

Per-model tables are still created lazily and there is still no Alembic
step: the DDL genuinely does not need versioning, because every entity
lives in the same `id` + `data` shape. What DOES need versioning is the
SHAPE OF THE DATA inside that column, and `primer/storage/migrations/`
owns that.

`run_migrations(sp, is_fresh_install=...)` runs from the API lifespan
after `initialize()` and BEFORE auto-bootstrap, so a migration only ever
transforms rows that were already there and never has to reason about
whether a reserved row exists yet. Three properties keep it safe:

- **Backend-agnostic.** Migrations operate through `Storage[T]` handles,
  never raw SQL, so Postgres and SQLite behave identically with no
  duplicated statements. The cost is paged reads plus per-row updates,
  irrelevant at the scale of providers, agents, and collections.
- **Idempotent.** Every migration is get-then-create, so a process death
  mid-run re-runs harmlessly.
- **Forward-only.** `system_state.schema_version` is stamped after each
  migration commits, so a crash resumes from the last completed version.
  A database reporting a version NEWER than the running build logs a
  warning and is left untouched; Primer has no rollback story, and
  guessing at one would be worse than refusing.

`schema_version = N` means migrations 1..N have been applied. The column
defaulted to `1` long before the runner existed, which correctly describes
every pre-runner install; `m001` is the retired no-op that kept the chain
starting at 1 (its legacy document-body move was replaced by the S2 clean
break, so it moves nothing and exists only so existing installs keep their
`SystemState.schema_version` accounting). A fresh install baselines
straight to `LATEST_VERSION` rather than running the chain against an
empty database.

To add one: create `mNNN_<slug>.py` exposing a class with `version`,
`description`, and `async apply(sp)`, then append an instance to
`MIGRATIONS`. The contract test pins that versions stay contiguous and
unique and that applying the chain twice is a no-op.

A migration reads rows written by the OLD schema from inside a build where
the models have already changed, so it may need its own view classes. The
table name is derived from `model_class.__name__.lower()`, so a class
named `LLMProvider` declared inside the migration addresses the same
table; `extra="allow"` then keeps every field the migration does not care
about intact across the read-modify-write. `m002_model_profiles.py` is the
worked example. `m010_default_workspace.py` is the one migration that
delegates instead of rewriting rows itself: it calls
`primer.bootstrap.prime.adopt_legacy_default_workspace`, the same function
the ensure pass calls (a baselined database never runs the migration, so
the rule lives in one function both call), and changes nothing on a fresh
install. `m011_seeded_agents_core_kit.py` rewrites seeded rows by
definition rather than by field: it reads the five seeded agents through a
migration-local `Agent` view, upgrades a row in place only while it still
equals a previously shipped definition (the frozen copy in
`primer.bootstrap.seeded_agents_v1`), writes only `description`,
`system_prompt` and `tools` through a `patch_if` guarded on the stored
description, and names an edited row in one warning rather than
overwriting it. `m014_approval_twin_policies.py` creates rows rather
than rewriting them: it seeds the approval policy of each twin of a crud
tool that has none, copying the gate fields of its crud sibling's
policy as stored when that is a plain `required` gate (through a
migration-local view, so a row the live model may reject is copied as
it is) and the shipped gate otherwise. Like the views, the twin table
and the policy ids it writes are frozen inside the migration rather
than imported from live code. `m015_seeded_agents_v3.py` applies
`m011`'s rule over every definition an earlier build seeded
(`PREVIOUS_SHIPPED`: the 2026-08-19 to 08-22 builds as `m006` left them,
v1 and v2) and moves an unedited row to the current definition. It
exists because `m011` had already run on deployed installs when its
v1-only "before" set was found too narrow, and a migration that has run
is never edited: the fix is a new version.
`m034_seeded_agents_v5.py` follows the same rule after the v4 wiki-loop
upgrade in m030: v4 joins the frozen `PREVIOUS_SHIPPED` lineage, and only
an unedited shipped definition moves to the current factory result. The
operator gains the moderator and bookkeeper role paragraphs; the other
four v5 definitions equal v4. The migration preserves the chosen profile
and unrelated fields, warns for edited rows, and is idempotent. To protect
concurrent prompt and tools edits despite scalar-only CAS, it acquires the
row/write lock with a description-preserving guarded write, rechecks the
returned current triple, and upgrades on that same transaction connection.
A changed triple rolls back the locking write too; prompt order matters,
tool order does not. No JSON text equality is used. Fresh
installs baseline to 34 and the ensure pass creates the same v5 definitions.
`m016_admin_run_gates.py` creates rows as `m014` does, for the
admin-tier writes (the approval policy writes, the toolset writes
whose body runs code on the server host, the harness install, sync
and uninstall): it creates the shipped gate of each tool that has no
policy under any id or spelling, and carries its own frozen copy of
the table and of the toolset gate's Rego text.
`m017_orphan_mcp_oauth_rows.py` deletes rather than writes: it removes
the MCP OAuth token rows, registered clients and pending sign-ins whose
toolset no longer exists (left by the toolset deletes before #852),
reading the toolsets and the three OAuth tables through migration-local
views (`extra="allow"`, so no sealed value is opened and a row of an
older shape still reads), every row before any delete, and looking the
toolset up right before each delete. A row whose toolset exists is never
touched.
`m019_drop_chat_relay_mode.py` removes one dropped field from stored
rows, the way `m003_session_cutover` removed the retired agent fields
from the same block: `ChatConfig` dropped `relay_mode` (stored, never
read) and forbids extras, so a channel row that still carries it does
not decode. It removes the key from every stored channel's
`config.chats` through a migration-local `Channel` view
(`extra="allow"`, `config` as a plain dict or null, so a row stored before the live model's default reads). It reads every row before
it writes any, and a row without the key is left alone.
`m020_harness_policy_rekey.py` rekeys the stored harness tool references
from the scoped id to the bare tool id (the approval gates' `tool_name`,
the MCP exposure allowlist, and the agent tool grants), so a harness
install keeps working after the harness rows moved to bare ids.
`m021_entity_ownership.py` gives seeded agents and the seeded workspace
template public access, and gives other unset agents, graphs, toolsets,
workspace templates and channels to the first enabled admin by
`created_at`. `m022_workspace_ownership.py` gives every unset workspace
to that first admin. Both leave a row alone when no eligible admin exists.
`m023_admin_default_workspace.py` records the install-wide default
workspace on the first admin's `User.default_workspace_id`.
`m024_cross_workspace_list_field.py` stamps `workspace_id` onto stored
external tool calls and tool approval records, taken from each row's
session, so the cross-workspace lists can filter on the column.
`m025_collection_ownership.py` makes the `system` wiki collection public,
keeps `_internal_*` collections ownerless and admin-only, and gives other
unset collections to the first admin. `m026_trigger_ownership.py` prefers
the enabled user behind a trigger's run-as principal, falling back to the
first admin; it also gives each ownerless subscription its trigger's
run-as principal (or the first admin) and disables the subscription for
review. `m027_harness_ownership.py` gives unset harnesses to the first
admin and copies each harness's access onto the agents, graphs, toolsets
and collections it installed.
`m028_infrastructure_public.py` makes the seven infrastructure tables
public (model profiles and the LLM, embedding, cross-encoder,
semantic-search, workspace and channel providers): a row with no sharing
of its own becomes public through migration-local `extra="allow"` views,
paged by id.
`m029_mcp_oauth_per_user.py` turns the MCP OAuth browser token sets
into the sign-in of the person who connected them: every per-person
row is copied under the `u-<sha256(toolset NUL user)>` key, the
bare toolset row is stamped and kept as the shared copy, the
client-credentials rows stay shared, and every pending sign-in is
dropped. `m030_seeded_agents_v4.py` is the next application of
`m011`'s rule: the frozen "previously shipped" set grows with the
v3 builds, and an unedited row still equal to a shipped definition
is rewritten to the current one.

### The `document_content` table

Knowledge documents are path-addressed and their bodies are the source of truth, so the body does not live under the generic `data` JSONB column with the `Document` entity row, nor in the vector store. Instead each `StorageProvider` hands out a `DocumentContentStore` (`primer/int/document_content.py`) via `get_content_store()`, backed by a dedicated `document_content` table that is a sibling to the JSONB entity tables rather than another `Storage[ModelT]` handle. Its columns are `document_id` (PRIMARY KEY), `collection_id`, `path`, `content`, and `updated_at`, with a `UNIQUE(collection_id, path)` index (the authoritative `path -> document_id` resolver) plus a `(collection_id)` index for prefix listing. Postgres stores `content` as `text` and `updated_at` as `timestamptz`; SQLite stores both as `TEXT`. The store exposes path-keyed reads (`get`, `get_by_path`, `resolve_id`), `upsert`, `delete`, `move`, and a prefix `list`. `list` returns entries in path order and never reads a body: `size` is the UTF-8 byte length (`octet_length` on Postgres, which reads the TOAST header instead of decompressing every body; `length(CAST(content AS BLOB))` on SQLite). With no `limit` it returns every entry, which grep and the document routes rely on; the optional `limit` (below 1 is a `BadRequestError` on both backends) and `after_path` (the last path of the previous page) page it by keyset on the unique `(collection_id, path)` index. Postgres full-text search (`search_fulltext`) matches through the GIN index on `to_tsvector('english', content)` - the match is index-backed (the index stores the parsed vectors, so matching re-parses no body). The query it matches is the most-words rewrite of the user query, applied once before the SQL (`_most_words_query`): websearch_to_tsquery ANDs every word, so a natural-language question would be a total miss unless one page held all of its words; the OR of the query's positive atoms matches every page holding any of them, each `-term` exclusion is repeated on every positive atom (websearch binds the dash only to the atom it follows, and AND binds tighter than OR), operator words (AND/OR/NOT, any case) are dropped, a quoted phrase stays a phrase and a dash in front of a quoted phrase (`-"phrase"`) is one exclusion atom, and a query with no positive atom stands as the original text (a dash-only query keeps its exclusions). The same rewritten query feeds the match, the headline and the rank, so `ts_rank` still puts the page matching more of the words first (each matched lexeme adds to the score). SQLite builds the same shape for FTS5 (`_fts_query`): the OR of the quoted positive tokens, a `NOT` per exclusion repeated on every positive atom, bm25 ordering the same way, and the legacy quoted-token AND form as the fallback when no positive atom remains (FTS5 has no leading NOT, so a dash-only query keeps the behaviour it has always had). It ranks only a bounded candidate set: an inner select picks at most `_FULLTEXT_CANDIDATE_CAP` (1000) matching `document_id`s through the index, and `ts_rank` (which re-parses the body it scores) runs only over those, where the pre-change query re-parsed every matching body (deferred X2.5). A query that matches more documents than the cap is therefore ranked over up to 1000 matching documents picked by the index scan (not a stable prefix: the candidate select has no ORDER BY); the ranking orders within that set, and the page (`limit`, at most 50 at the tool rung) is best-first within it. A stored generated tsvector column was considered and rejected: the `ALTER TABLE` rewrites the whole table under an ACCESS EXCLUSIVE lock at boot, and retiring the expression index would break a rollback. It runs `ensure_schema()` at startup, as does the event store, and both treat the loser of a concurrent create (two pods booting together) as success (see `docs/dev/subsystems/knowledge.md`). It is the only first-class table outside the one-table-per-model rule; the vector index over the same bodies is separate and optional.

The vector / semantic-search store is a separate provider family (`VectorStoreProvider` with pgvector, pgvectorscale, and lance backends, configured by `SemanticSearchProvider` rows) and is not part of this entity-storage layer; see the semantic-search subsystem and provider-pattern docs.

## 6. Wiring

Storage is selected once, at lifespan start, from `AppConfig`. `AppConfig` (`primer/api/config.py`) has no flat `db_*` fields: storage is a single `db: StorageProviderConfig | None` (default `None`) plus an optional `db_schema` string used only as a Postgres-schema override for test isolation. Because every field has a default, `AppConfig()` with no env vars and no TOML constructs successfully and lands on embedded SQLite. Env vars use the `PRIMER_` prefix with `__` as the nested delimiter, so `PRIMER_DB__PROVIDER` and `PRIMER_DB__CONFIG__PATH` map onto the discriminated `db` field; `settings_customise_sources` orders init args > env > TOML (`PRIMER_CONFIG_PATH`) > `.env` > secrets.

```mermaid
sequenceDiagram
    participant Lifespan as app.py lifespan
    participant Build as _build_storage_provider
    participant Factory as StorageProviderFactory
    participant Provider as StorageProvider
    participant Consumer as routers / deps / claim engine

    Lifespan->>Build: _build_storage_provider(config)
    Build->>Build: config.db is None? -> SQLite at ~/.primer/db/data.sqlite
    Build->>Build: apply db_schema override only for PostgresConfig
    Build->>Factory: create(StorageProviderConfig)
    Factory->>Provider: PostgresStorageProvider | SqliteStorageProvider
    Lifespan->>Provider: await initialize()
    Lifespan->>Lifespan: stash on app.state.storage_provider
    Consumer->>Provider: get_storage(ModelT)
    Provider-->>Consumer: cached Storage[ModelT]
```

`_build_storage_provider` (`primer/api/app.py`) reads `config.db`; when `None` it constructs `StorageProviderConfig(provider=SQLITE, config=SqliteConfig(path=~/.primer/db/data.sqlite))`. The `db_schema` override is applied only when the resolved config wraps a `PostgresConfig` (SQLite has no schema concept). The lifespan then `initialize`s the provider, runs first-boot auto-bootstrap when `system_state.bootstrap_completed_at` is NULL, and stashes the provider on `app.state.storage_provider`. Routers and dependencies reach storage through `primer/api/deps.py`: `get_storage_provider` returns the singleton, and per-model `Storage[T]` helper deps (one per persisted type) call `get_storage(model_class)`. The CRUD router factory (`primer/api/routers/_crud.py`) and `Q` (`primer/storage/q.py`) are the two seams most router code uses on top of the bare `Storage` handle; routers across `channels`, `knowledge`, `api_tokens`, `tool_approval`, the auth middleware, and the trigger subsystem build their predicates through `Q` rather than hand-rolling `Predicate` trees.

Storage and scheduler are independent provider-factory configs. SQLite storage pairs only with the in-memory scheduler (single-process); the `leases` table already exists in the SQLite schema anticipating a future SQLite scheduler, but cross-process workers against SQLite are unsupported. When `config.scheduler` is `None` and the runtime is a worker mode, the lifespan injects an in-memory scheduler rather than failing fast, so the clone-and-run path never throws a config error. Inside the scheduler block, the `config` sub-key may be omitted or left empty: it defaults to the provider's own config model, so `PRIMER_SCHEDULER__PROVIDER=postgres` alone is enough to boot. A non-empty `config` is validated as that provider's fields, and unknown keys (including a key belonging to the other provider) are dropped with a warning naming the provider and the keys, so an upgrade never breaks a config that worked.

## 7. Testing patterns

Storage tests live under `tests/storage/`. `test_storage_contract.py` runs the same CRUD, pagination, predicate, ordering and `patch_if` scenarios (`_patch_scenarios.py`; the same scenarios also run against the shared in-memory test fake in `test_patch_if_fake.py`, so a fake that diverges fails a scenario instead of quietly misleading every test that uses it; the fake keeps the raw stored document per row, exactly as the backends do, and `test_patch_if_postgres_fixup.py` pins the Postgres statement sequence without a database) against both backends (Postgres skipped when no DSN is present), which is how the two backends stay behaviourally identical despite the duplicated translators. `test_patch_if_postgres_multi_value_guard.py` (Postgres lane only) races two real writers on one row lock and pins that a blocked `patch_if` is re-checked against the version the other writer committed, for a `where` list as for a single value. Backend-specific suites (`test_sqlite_provider.py`, `test_sqlite_storage.py`, `test_sqlite_predicate.py`) cover lifecycle, CRUD, and the SQLite translator; `test_factory.py` covers both factory branches plus the unknown-enum `ConfigError`; `test_cursor.py` covers the shared cursor helpers; `test_system_state.py` covers the singleton row; and `test_q.py` covers the `Q` builder (field validation, dotted-path regex, `or_` combinator, empty-build `ValueError`). The CRUD-factory extensions that sit on top of storage are covered under `tests/api/routers/` (`test_crud_scope_field.py`, `test_crud_managed_by_field.py`, `test_crud_references.py`, `test_crud_cdc_kind.py`, `test_cdc_registry.py`). The end-to-end SQLite journey at `tests/e2e/test_sqlite_multi_router_journey.py` boots the API against a `tmp_path`-resident SQLite file and exercises multiple routers. Per-test API-key and bearer-token values are read from env vars rather than inlined.

`test_locking_transaction.py` checks token ownership, ordering (including missing
rows), CDC atomicity, caught failures, real SQLite peer-process writers and queued
cancellation at BEGIN, rollback and COMMIT. Its `@needs_postgres` cases run in the
existing mandatory `tests/storage -m postgres` CI lane and must actually pass;
serial SQLite/fake checks alone do not establish PostgreSQL acceptance.

## 8. Historical decisions

- **Entity storage is pluggable behind a `StorageProvider` ABC with the provider owning the pool and handing out per-model `Storage` handles.** Why: one application constructs one provider per backend at startup and shares its pool across every model handle, keeping connection management in one place. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **A second SQLite backend was added behind the same ABC, configured through a discriminated `StorageProviderConfig` so the factory dispatches on `provider`.** Why: a first-time or single-developer install must work with no provisioning, which embedded SQLite at `~/.primer/db/data.sqlite` provides while Postgres remains the production opt-in. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **A single shared aiosqlite connection per provider was chosen over a pool.** Why: aiosqlite already serialises every query through one background thread and SQLite writes are exclusive, so pooling adds no throughput; WAL mode still lets external readers inspect the file concurrently. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **WAL plus `synchronous=normal` were picked as the default PRAGMA pair.** Why: the standard recommendation for embedded write-heavy workloads, trading one fsync per checkpoint for acceptable durability in the embedded and dev use case. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **Two backend-specific predicate translators were kept rather than a shared AST plus per-backend emitter.** Why: the SQLite port alone did not justify the maintenance cost of an abstract op tree, and a parametrised contract test keeps both backends honest on identical scenarios; revisit only when a third backend appears. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **The opaque base64-JSON cursor encode/decode was extracted into a shared module while the keyset-seek `WHERE` clause stayed backend-specific.** Why: the cursor payload is provider-agnostic and worth sharing, but the SQL fragment that consumes the decoded keys is backend-specific and belongs with each storage class. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **Per-model tables are created lazily on first handle use rather than as a single migration.** Why: it mirrors the Postgres backend, keeps unused models out of the schema, and avoids an Alembic dependency. The deferred half of this, versioning the data shape inside the JSONB column, is now covered by the migration runner described above; the DDL itself still needs no versioning. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **`AppConfig` collapsed the spec's flat Postgres-only `db_*` knobs into a single optional `db: StorageProviderConfig | None` field defaulting to SQLite.** Why: every config field needed a default so `AppConfig()` constructs with zero provisioning, and the provider-factory shape keeps the storage knobs in one discriminated place. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **Find endpoints accept a POST JSON body of `(predicate, page, order_by)` and the API translation is identity over `Storage.find`.** Why: predicate trees are too complex for query params and the storage ABC already returns clean page-response shapes, so keeping the translation as identity avoids drift between the API and storage shapes. Spec: docs/superpowers/specs/2026-05-08-rest-api-foundation-design.md.
- **`Q[ModelT]` was added to validate field names against `model_fields` at call time.** Why: `FieldRef.name` is interpolated into SQL because column references cannot be parameterised, so validating field names at the `Q.where` call site closes the field-name injection vector that the prior hardcoded-string convention only enforced informally. Spec: docs/superpowers/specs/2026-05-27-crud-factory-levelup-design.md.
- **Pagination defaults were standardised at 20 in `parse_page` with no per-router factory override.** Why: there are no entities that need a non-default page size through the factory, so the spec's `default_page_size` parameter was designed away and the few hand-built endpoints that need a different default override it inline. Spec: docs/superpowers/specs/2026-05-27-crud-factory-levelup-design.md.
- **The `TurnLogRecord` storage entity was added for the graph executor's turn-log path, materialised through the standard `Storage[T]` interface with no special semantics.** Why: turn-boundary observability data for the storage-backed graph executor fits the generic per-model table shape, so it needs no dedicated storage surface. Spec: docs/superpowers/specs/2026-06-05-per-session-turn-log-design.md.
- **The env-var prefix is `PRIMER_` with `__` as the nested delimiter and `PRIMER_CONFIG_PATH` as the TOML override, not the spec-era `MATRIX_`.** Why: the implementation standardised on the `PRIMER_` namespace, so `PRIMER_DB__PROVIDER` and `PRIMER_DB__CONFIG__PATH` are the canonical keys for selecting a backend. Spec: docs/superpowers/specs/2026-05-24-sqlite-storage-and-optional-config-design.md.
- **SQLite serves every request from one shared connection, and anything that unwinds on it rolls back without losing the exception it is unwinding.** Why: `SqliteStorageProvider` has one `aiosqlite` connection and one `_write_lock`; every writer holds the lock from its first statement to its commit (`_write_guard`, `transaction`, pinned structurally by `tests/storage/test_write_guard_coverage.py`) and `read_snapshot` holds it across a consistent pair of reads. `BEGIN` runs on aiosqlite's worker thread and a queued statement cannot be recalled, so a task cancelled while it awaits `BEGIN` (a browser leaving a page mid-request) used to leave the connection inside a transaction nothing tracked, after which every request failed with "cannot start a transaction within a transaction" until restart; `_begin` now rolls back on a cancellation, and `_rollback_while_unwinding` makes a rollback that itself fails log and let the original error or `CancelledError` propagate, on all four unwinding paths (`_begin`, `transaction`, `read_snapshot`, `_write_guard`). A `BEGIN` that fails on its own is untouched. The one residual is a future writer that executes on the connection without the guard: its uncommitted statement would be rolled back by a cancelled `BEGIN`, which the structural test exists to prevent. `tests/storage/test_sqlite_cancelled_begin.py` pins the mechanism with an injected cancellation and with a real task cancelled while `BEGIN` is queued behind a busy worker thread.

### Workspace publisher approval migration

`m035_workspace_publish_gate.py` creates the missing `publish_service` tool approval
policy with required approval and admin-only approvers (a tool of the removed
services feature; the row is inert data now that the tool is gone). It is a forward migration;
M016's frozen table and text are unchanged. Existing policies under any id and
`system` or `_system`, including disabled or custom operator choices, remain
untouched. The canonical policy ID is the same as the fresh-install seed. A
concurrent create is accepted only after confirming a policy exists. An unrelated
row occupying that ID is preserved and fails the migration, so version35 is not
stamped over a missing gate. Other storage failures likewise leave the version at
34 for retry. Fresh-install seeding supplies the same gate without running old
migrations. Migration lock serialization is not an operator-write transaction;
concurrent custom duplicate policies retain the resolver's fail-closed behavior.

### Shipped-gate disabling migration

`m036_default_gates_disabled.py` switches every shipped default tool approval
gate off (no tool is approval-gated by default; the rows keep their ids, gate
shapes and approvers, so an operator who enables one gets the tuned gate). It
carries a frozen table of every shipped id - the deterministic
`tool-approval-policy-<toolset>-<tool>` of each `DEFAULT_GATED_TOOLS` entry as
it ships (the curated writes and the generated route-tool mutators, 155 rows),
the retired `_system` spelling of the `system` tools (12 rows an older boot
seeded under it), and the three harness lifecycle ids migration 16 created
under the scoped tool names (migration 20 re-keyed the tool name but kept the
id) - as `(policy_id, toolset_id, tool_name)` triples, and per entry sets
`enabled=False` on a row whose stored key matches. A row under any other id is
an operator policy and is never touched; a row sitting on a shipped id with a
different `(toolset_id, tool_name)` key is an occupant and is left alone, a
missing row is skipped, an already-disabled row is a no-op, and a concurrent
writer wins, so a second run changes nothing. It is update-only, one row at a
time, and stamps version 36 only after success.

### Read-doc-content reference drop migration

`m037_drop_read_doc_content.py` drops the stored references to the removed
system tool `read_doc_content` after the system toolset removed the tool (its
workspace-file reads are `workspace__read`'s, and the document-shaped name
implied the converter
that stopped shipping with the v2 ingest package). No alias ships: the old
scoped id is dead, so every stored reference is dropped or re-pointed in
place. The agents' tool lists lose the id and nothing is re-bound in its
place (the session file tools are agent-implicit, injected by the workspace
binding, not picked from a registered toolset). A graph `tool_call` node that
calls it is re-pointed at `workspace__read` (a node is a call site, not a
binding; the executor dispatches a workspace-scoped id through the workspace
session's tool manager). The approval policy rows at (`system`,
`read_doc_content`) and at the retired (`_system`, `read_doc_content`)
spelling are both deleted (the m035 both-spellings precedent: a gate row under
either spelling is the same gate, and the live resolver reads both), and the
MCP exposure allowlist loses the id (workspace tools have no MCP surface).
Session transcripts are left as they are: a past tool call names the tool it
was called under, a record, not a lookup. It works on frozen local views of the rows (the
key plus the field it touches, every other stored field kept as it is, no
live-module imports), so a stored row the live model might reject is still
read and written back (the m002/m003/m019 pattern). Rows are paged by id
(keyset), so a step may delete or rewrite the row it was handed without
skipping or repeating a page, and a concurrent writer winning a lost update
or delete is a no-op. It is idempotent, so a failed step can be retried, and
stamps version 37 only after success.

## Dormant work-priority column

`leases.work_priority` is an additive non-null integer with default zero and a
0..1000000 check. Initialization does not backfill nonzero values or replace the
legacy claim indexes. Existing creation-intent indexes are retained. Explicit bounded offline preparation and the mixed-version
limits are described in [claim-machine](claim-machine.md#work-priority-groundwork-not-activated).
Production factories do not enable priority ordering yet.
