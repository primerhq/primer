# Storage

## 1. Purpose

Every addressable entity (providers, agents, graphs, collections, documents, sessions, channels, triggers, tokens, turn-log records) is persisted behind one backend-agnostic interface. `StorageProvider` (`primer/int/storage_provider.py`) owns the shared backend state (a connection pool, or one embedded connection) and hands out model-bound `Storage[ModelT]` handles (`primer/int/storage.py`), the CRUD and search surface for one Pydantic model. Callers ask `provider.get_storage(Model)` and never learn which backend answers.

Two backends exist: `PostgresStorageProvider` (`primer/storage/postgres.py`, an asyncpg pool over JSONB tables) and `SqliteStorageProvider` (`primer/storage/sqlite.py`, one aiosqlite connection over JSON text). SQLite is the zero-config default; Postgres is the production path and the only one for cross-process workers. `StorageProviderFactory.create` (`primer/storage/factory.py`) picks one from a discriminated `StorageProviderConfig`.

The claim engine's `leases` table ([claim-machine](claim-machine.md)), first boot ([auto-bootstrap](auto-bootstrap.md)), the CRUD router factory ([rest-api](rest-api.md)) and the vector store ([semantic-search](../subsystems/semantic-search.md)) have their own pages.

## 2. Visual overview

```mermaid
classDiagram
    class StorageProvider {
        <<abstract>>
        +initialize()
        +aclose()
        +get_storage(model_class) Storage
        +get_content_store() DocumentContentStore
        +get_event_store() EventStore
    }
    class Storage {
        <<abstract>>
        +get(id)
        +create(entity)
        +update(entity)
        +patch_if(id, patch, where)
        +delete(id)
        +find(predicate, page, order_by)
    }
    StorageProvider <|-- PostgresStorageProvider
    StorageProvider <|-- SqliteStorageProvider
    Storage <|-- PostgresStorage
    Storage <|-- SqliteStorage
    StorageProviderFactory ..> StorageProvider : create()
```

A provider is built once per process, initialised, and then caches one handle per model class. Per-model tables are created on a handle's first use, not at boot.

A model may list fields in `_storage_only_fields` and mark them `exclude=True`: ordinary dumps, API responses and schemas omit them, and `dump_for_storage` (`primer/model/common.py`) adds them back. Backends do not special-case models. The session responder ledger uses this.

## 3. Public surface

### Provider

| Operation | What it does |
|---|---|
| `initialize()` / `aclose()` | Open the backend and run the eager schema setup / tear it down. Both idempotent |
| `get_storage(model)` | The cached handle for a model |
| `get_content_store()` | The path-keyed store of user-document bodies (section 5) |
| `get_event_store()` | The append-only platform event log. Both backends append `<kind>.created` / `updated` / `deleted` on every write of a model with a registered kind (`primer.events.registry.kind_for_model`) |
| `get_system_state()` and the `set_*` methods | The singleton `system_state` row (`primer/model/system_state.py`); see [auto-bootstrap](auto-bootstrap.md). `set_session_secret` writes only when none is stored, so racing processes converge on one |
| `migration_lock()` | Cross-process lock around the migration chain |
| `transaction()` | Both backends, not on the ABC: one transaction whose `conn` is passed to `Storage` and content-store writes; commit on clean exit, rollback on any exception |
| `locking_transaction(models=...)` | The opt-in row-locking unit below |

### Model operations

| Operation | Behaviour |
|---|---|
| `get(id)` | The entity or `None`; backend errors propagate, they are never read as missing |
| `create(entity)` | `ConflictError` on a duplicate id |
| `update(entity)` | Replaces the whole row; `NotFoundError` if absent |
| `update_unless(entity, field=, forbidden=)` | An `update` skipped atomically (returns `None`) when the current row already holds `forbidden` |
| `patch_if`, `patch_if_or_current` | Field-scoped compare-and-set, below |
| `delete(id)` / `delete_if(id, where=)` | Unconditional (`NotFoundError` if absent) / guarded, below |
| `list(page, order_by)`, `find(predicate, page, order_by)` | Paginated reads; `predicate=None` equals `list`. `BadRequestError` for an untranslatable field |
| `count_by(field, values, predicate=)` | Counts per value of a text field, in one grouped query |
| `find_ids(predicate)` | `(id, access)` for every match without decoding rows, for sharing checks |

**Writers that must not erase each other use `patch_if`, never a whole-row `update` from a snapshot.** A snapshot write silently drops another writer's cancel flag or reply.

**A row that no longer decodes fails the read.** `get`, `list`, `find` and the write read-backs raise `RowDecodeError` (500), and one bad row fails the whole page. The message names model and id, never the stored values, which may include credentials; the pydantic error stays on `cause`. Reference checks treat an unreadable graph row as a delete blocker, not as a pass (`primer/storage/references.py`).

### `patch_if`

It writes only the named fields, and only if the row's current document matches `where`, in one statement the database evaluates against the current row version. It returns the stored entity, `None` when the guard refused, and `NotFoundError` when the row is gone. `patch_if_or_current` also returns the refused row: `(None, current)`.

- `patch` is a shallow top-level merge. `set_paths` sets nested leaves after it; a missing, null or scalar parent is first replaced by `{}`, so siblings survive. An **array** parent is replaced too, destroying the array.
- Limits (`primer/storage/_patch.py`): paths 4 deep, 32 patch keys, 16 leaves, 4 distinct parents. Keys and path parts may not contain quotes, backslashes or control characters, and every string must be UTF-8 encodable; both fail with `PatchSpecError` before any SQL. Route arbitrary text (node ids, tool call ids) through `primer.session.yields.leaf_key_for`.
- `where` is required, non-empty and maps top-level fields (never `id`) to a **list** of allowed values. Values compare as typed JSON scalars (`True` is not `1`; `1` equals `1.0`); `None` matches an absent or null field.
- On Postgres the list is `= ANY(ARRAY(SELECT ...))`, never `IN (SELECT ...)`: the planner turns `IN` into a semi-join, and the re-check after waiting on a row lock then sees only the first matched value.
- Take the value for "the row I read" from `raw_generation(row, field)`. Re-formatting it in Python never matches.
- Values are stored canonically: the resulting document is validated before commit (a patch that would make the row unreadable rolls back), then each touched field is rewritten to the model's own dump in the same transaction. A field the model does not have (unless it allows extras) is refused and rolls back the whole call; so is a value strict JSON cannot hold (`PatchValueError`, a `PatchSpecError`).
- A guard naming a non-nullable field's default also matches a row too old to have the key. For a **nullable** field with a non-null default it does not: guard such rows with `None` or on another field.
- A model built with `model_copy(update=...)` runs no validators. A whole-row `update` can then store a value that later reads differently, and no guard built from a read will ever match. Validate before writing.
- `primer.storage.cas.patch_if_checked` re-reads after a refusal; if the fresh row still satisfies `where`, it logs ERROR and counts `storage_cas_drift_total{model}` (a serialisation disagreement, not a race). A real concurrent write can raise a false alarm.

### Row-locking transactions

`locking_transaction(models=(A, B))` is opt-in: Postgres, SQLite and the test fake implement it, and nothing uses it implicitly. It prepares the model and event tables first, then yields a `conn` token bound to that provider, task, models and lifetime.

- Declare every model up front and pass the token to every read and write. A missing or foreign token, an undeclared model, a nested unit or an operation from a child task (even without the token) is refused before the database is touched.
- `get_for_update(id, conn=)` locks the row until the unit ends. Postgres uses `SELECT ... FOR UPDATE`; SQLite takes `BEGIN IMMEDIATE` and holds the writer lock, excluding every other writer of the database. A missing row returns `None` with **no gap lock**; settle a missing id with `create`'s conflict.
- Lock rows in ascending `(table name, id)` order, counting writes that lock implicitly. The token enforces it.
- While holding locks, do no external, claim-engine, other-connection or non-model-store I/O. `list` and `find` are not available. Keep it short.
- A clean exit commits model changes and their events together. An error or cancellation rolls back. A failed storage operation inside makes the unit rollback-only even if caught: a clean exit then raises `ConfigError`. Argument refusals made before any SQL do not.
- Cleanup completes before the writer lock or connection is released, even under repeated cancellation. SQLite closes and invalidates its connection if a rollback fails; discard that provider.
- **A failed or cancelled COMMIT has an unknown outcome.** Re-read durable state; never read it as rolled back or replay side effects.
- The token's `rollback_complete` is true only after a body-triggered rollback and all cleanup succeeded. It is not a commit receipt.

### Guarded delete

`delete_if(id, where=, conn=)` runs one `DELETE ... RETURNING` with the same guard rules as `patch_if`, returning `False` for a missing or mismatched row and emitting no event. On `True` the `<kind>.deleted` event is written on the same connection. With no `conn` it opens its own locking unit; inside one, pass the token. A legacy `transaction()` scope or a raw connection is refused. Unsupported backends raise `NotImplementedError`, with no read-then-delete fallback.

### Queries and pagination

A predicate (`primer/model/storage.py`) is a binary tree of `Predicate`, `FieldRef` and `Value` (discriminated on `kind`, so it round-trips through JSON). Operators: `EQ NE LIKE ILIKE GT LT GE LE IN CONTAINS IS_NULL IS_NOT_NULL AND OR`; `CONTAINS` tests a JSON array for a scalar. `IdsOf(model, where)` is a server-built `IN` sub-select (never accepted from a request); `Storage.supports_ids_of` says a backend renders it, and others match nothing.

`Q[ModelT]` (`primer/storage/q.py`) builds predicates and checks field names against the model when `where` is called. Use it: field names are interpolated into SQL because columns cannot be bound.

Pages are `OffsetPage(offset, length)` or `CursorPage(cursor, length)`, `length` 1 to 200, and the response mirrors the request. Ordering always ends with `id ASC`.

- **A secret-bearing field cannot be filtered or sorted on**, because the database compares the stored document, where the secret is sealed or, without a key, in clear. `holds_secret` marks a field whose type tree holds a masked value anywhere. `refuse_secret_fields` is called by the list and find routes and tools (422), and both SQL renderers refuse the path again.
- **A cursor belongs to its request.** It holds only the served values of this request's sort keys plus `id`; `_decode_cursor_for` accepts exactly those, with plain-type values checked, and answers 400 otherwise.

### Secrets in a row

Stored secrets are encrypted. `secret_fields_of` (`primer/storage/secret_fields.py`) names the fields of a model that can hold one: every `SecretStr`, and any URL with a password. The provider's `sealer` (`primer/storage/sealing.py`) seals them on `create`, `update` and `patch_if` and opens them where a backend reads a row, so a caller never sees the sealed form. A sealed value is `v2.<key id>.<nonce and ciphertext>` (AES-256-GCM), bound to its table, row id and field path: copied anywhere else it does not open. `system_state.session_secret` is sealed the same way. Where the key comes from is in [secrets](../subsystems/secrets.md).

- A secret that does not open fails the read with `RowDecodeError`. Without a key a provider stores text as it is and cannot read a sealed row.
- A secret given in the sealed form is refused on write (`ValidationError`), so nobody can plant one.
- `patch_if` seals its values before the statement. Its rewrite in the same transaction seals any other secret of the row that is still plain.
- A `where` guard cannot compare a secret, because no two seals are alike: `PatchSpecError` unless every allowed value is `None`. Guard another field.
- The change event of a write carries the sealed document, and a read of the event serves the mask.

For the start and for key commands, `raw_rows` and `write_raw` read and compare-and-set a row as stored, and `raw_session_secret` and `write_raw_session_secret` do the same for the session secret; none of them appends an event or moves `updated_at`. `drop_old_copies` removes replaced values from disk (SQLite rewrites the file, rebuilds the full-text index and empties the write-ahead log), `rewrite_payloads` of the event store rewrites stored event payloads, and `KeyState` (`system_state.encryption`) records the key id and what is still to be rewritten.

## 4. How to add a new implementation

1. Subclass `StorageProvider` and implement its abstract operations (lifecycle, the three stores, the `system_state` setters and `migration_lock`). `ping` has a default, and so does the raw access for stored secrets, which stores nothing sealed: a real backend implements it.
2. Subclass `Storage` (`get`, `create`, `update`, `update_unless`, `patch_if`, `delete`, `list`, `find`). Use the shared table-name rule, serialise with `dump_for_storage`, seal and open each row with `provider.sealer`, and translate predicates with the same meaning.
3. Reuse the cursor helpers (`primer/storage/_cursor.py`); only the keyset `WHERE` is backend-specific.
4. Add the enum value and config arm with its validator (`primer/model/providers/storage.py`), and the factory branch with a lazy import.
5. Map backend errors to `ConflictError`, `NotFoundError`, `BadRequestError`, `ProviderError`, `ServerError` and `ConfigError`.
6. Add the backend to the contract test, which runs the same scenarios everywhere.

## 5. Existing implementations

### Shared rules

- Table names are the lowercased class name; `Session` and `WorkspaceSession` both use `sessions`.
- Every write and comparison uses `dump_for_storage`: it holds secrets and URL passwords as they are (sealed on the way into the row, see [Secrets in a row](#secrets-in-a-row)), so a fingerprint taken from an ordinary dump is wrong.
- Predicates have two translators (`_predicate.py`, `_sqlite_predicate.py`), kept in step by the contract test: numeric casts from field types, an empty `IN` is false, an unknown field is `BadRequestError`.

### Postgres

Each table is `id` text primary key, `data` jsonb, `created_at` and `updated_at`. There is no whole-document GIN index (old tables keep one, safe to drop once no rollback past that release is needed). `initialize` creates only the schema (`PostgresConfig.db_schema`, checked as an identifier), the coordinator `rate_limit_lease` and `leader_lease` tables, `leases` with its indexes, and `system_state`. Lease ordering, including `work_priority`, is described in [claim-machine](claim-machine.md#work-priority).

**Indexes** come from `_HOT_FIELD_INDEXES` (by table): expression indexes for hot equality lookups and listing order, and GIN indexes on `access.members` for the shareable tables. On a new table they are created with it in one transaction. On an existing table:

- A missing **unique** index is built inline before the table is usable (up to an hour), since a write could insert the duplicates it forbids. Duplicate rows make the table fail with `ProviderError`, except `user_username_uniq`, which is skipped with a warning until the rows are repaired and the process restarts.
- A missing or invalid non-unique index is built in the background with `CREATE INDEX CONCURRENTLY`: at most 2 at once, retried after 30 s, 2 min, 10 min and 30 min, cancelled by `aclose`.
- To avoid the inline lock on a large table, create the unique index yourself first with `CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS` and the same name.

`modelprofile`, `agent` and `graph` also get `pg_trgm` indexes for `?q=` search; without the extension right, the search scans and boot continues.

**Pool.** `PoolConfig` (`max_size` 25, `acquire_timeout` 30 s, also the command timeout). `BoundedPool` applies the acquire timeout to every `acquire()` that passes none, so a saturated pool raises instead of hanging. TCP keepalive (`tcp_keepalive_idle_seconds` 60, `interval` 10, `count` 3; idle 0 turns it off) makes a dead idle `LISTEN` connection surface in about 90 s; it reaches the socket through a private asyncpg attribute and degrades with a warning. The pgvector pool does the same. `max_lifetime` is accepted and not enforced.

### SQLite

Tables are `id TEXT PRIMARY KEY, data TEXT` plus timestamps. `initialize` creates the parent directory, sets `journal_mode` (`wal`), `synchronous` (`normal`), `busy_timeout_ms` (5000) and `foreign_keys`, and creates `leases` and `system_state`.

**One connection serves everything.** Every writer holds `_write_lock` from its first statement to its commit (`_write_guard`, `transaction`; `read_snapshot` holds it for consistent reads). A new writer that skips the guard can be rolled back by another task's cancellation. A cancelled `BEGIN` is rolled back, and a failing rollback never replaces the original error.

`UNIQUE` violations become `ConflictError`, operational errors `ServerError`, others `ProviderError`.

### Data migrations

The tables are one `id` + `data` shape, so there is no DDL versioning. What is versioned is the shape of the data, by `primer/storage/migrations/`. The chain starts at `BASELINE = 49`, the version every 1.0 release ends at. An older or unversioned database is refused (`DatabaseTooOldError`) before anything changes: start it once with 1.0.3 first. `primer api`, `worker` and `init` exit non-zero with that message.

`prepare_storage` runs in every boot (API, worker, `primer init`) after `initialize()` and **before** auto-bootstrap: it refuses a too-old database, ensures the content and event schemas, then runs pending steps under `migration_lock` (a Postgres advisory lock; a file lock beside the SQLite database). Steps must be:

- Backend-agnostic: through `Storage` handles, never SQL.
- Idempotent: a stop between rewriting rows and stamping reruns the step. `schema_version` is stamped after each.
- Forward only: a database newer than the build logs a warning and is left alone.

A fresh install (`is_fresh_install`, judged from the rows, not only the bootstrap marker) is stamped with `LATEST_VERSION` and runs nothing.

**Adding a step:** add `mNNN_<slug>.py` with `version`, `description` and `async apply(sp)`, and append it to `MIGRATIONS`. Page rows with `primer.storage.migrations._rows`. Old rows may need a view class of the same name (the table comes from the class name) with `extra="allow"` so unknown fields survive. Never edit a shipped step. A view class declares no secret, so it keeps a sealed value as text: a step may not move one to another table, row id or field path (it would not open), and may not write a new secret through a view (it would be stored plain). A step that moves seeded agents moves only rows still equal to the previous definition; a digest of it is enough.

### The `document_content` table

Document bodies are the source of truth and live in their own table, reached through `get_content_store()` (`primer/int/document_content.py`): `document_id` (primary key), `collection_id`, `path`, `content`, `updated_at`, with a unique `(collection_id, path)` index that resolves paths. `list` returns path order without reading bodies and pages by keyset on `after_path`. Both this store and the event store call `ensure_schema()` at startup and treat losing a concurrent create as success.

Full-text search uses the Postgres GIN index on `to_tsvector('english', content)` or SQLite FTS5. The query is rewritten to match **any** word (excluded words and phrases stay excluded), so a plain question is not a total miss. Postgres ranks at most 1,000 matching candidates (`_FULLTEXT_CANDIDATE_CAP`). Vector indexing is separate and optional.

## 6. Wiring

`AppConfig.db` (default `None`) holds the provider config, and `db_schema` only overrides the Postgres schema for tests. With no `db`, `_build_storage_provider` (`primer/api/_app_bootstrap.py`) uses SQLite at `~/.primer/db/data.sqlite`. Variables are `PRIMER_DB__PROVIDER`, `PRIMER_DB__CONFIG__...`; precedence is in [rest-api](rest-api.md).

**Encrypting the Postgres connection.** `tls` (`disable`, `prefer`, `require`, `verify-full`; `PRIMER_DB__CONFIG__TLS`) and `tls_ca` (PEM text or a file path, only with `verify-full`; `PRIMER_DB__CONFIG__TLS_CA`) become asyncpg's arguments in `connect_arguments` (`primer/common/postgres_tls.py`), which the storage pool, the vector pools and the vector probes all use. Unset leaves the driver's own choice: `PGSSLMODE`, else TLS when the server offers it. `verify-full` checks the certificate against `tls_ca`, or the system's CAs, and the host name; with it asyncpg reads none of the `PGSSL*` certificate variables or `~/.postgresql` files, so no client certificate is sent. A Unix socket host uses no TLS. `GET /v1/setup/protection` tells an admin which connections are encrypted, read from primer's own end of each.

```mermaid
sequenceDiagram
    participant L as lifespan
    participant P as StorageProvider
    L->>P: build from config, initialize()
    L->>P: prepare_storage (schema, migrations)
    L->>P: resolve session secret, first-boot bootstrap
    L->>P: get_storage(Model) on demand
```

Routes reach the provider through `primer/api/deps.py`. The scheduler is configured separately: SQLite pairs only with the in-memory one (also the default when none is set), and `PRIMER_SCHEDULER__PROVIDER=postgres` alone boots the Postgres one, dropping unknown keys with a warning. At start, session recovery re-arms claims with a filtered `find()` (running sessions, and claimable ones that have not ended), so boot never loads the whole history.

## 7. Testing patterns

`tests/storage/test_storage_contract.py` runs one set of CRUD, paging, predicate, ordering and `patch_if` scenarios on every backend and, for `patch_if`, on the in-memory fake, so a diverging fake fails. Postgres cases run in the CI `postgres` lane (`@needs_postgres`); a SQLite or fake pass is not Postgres evidence. Locking has real SQLite peer-process and queued-cancellation tests, and the pool hook has tests that fail if an asyncpg upgrade moves the socket.

## 8. Historical decisions

- **A provider owns the pool and hands out per-model handles**, so connection management is in one place.
- **SQLite was added as the zero-config default** so a single developer needs no database; one connection, because SQLite writes are exclusive and a pool would add nothing.
- **Tables are created lazily**, keeping unused models out of the schema and avoiding Alembic.
- **Two predicate translators rather than a shared operator AST**: the SQLite port did not justify it; revisit with a third backend.
- **Find endpoints take a JSON body of predicate, page and order, passed through to `Storage.find` unchanged**, so API and storage shapes cannot drift.
