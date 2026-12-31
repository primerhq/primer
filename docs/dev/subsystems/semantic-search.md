# Semantic search

## 1. Purpose

The semantic-search subsystem owns the vector-retrieval half of the platform: it
turns text queries into ranked hits over indexed document chunks. It covers four
concerns:

- The **SemanticSearchProvider (SSP)** entity and its per-row registry, which
  promote a vector-store backend (pgvector, pgvectorscale, LanceDB) into an
  operator-managed CRUD row rather than a single process-wide config field.
- The **vector stores** themselves (the `VectorStore` ABC plus the pgvector and
  Lance backends) that physically hold and rank embeddings.
- The **retrieval-augmentation pipeline** in `CollectionSearcher`: optional
  cross-encoder reranking (CER) layered on top of raw vector search.
- **Internal search** (the self-describing capability catalog): the toggle
  (`InternalCollectionsConfig` plus `POST /v1/internal_collections/bootstrap`)
  that turns on semantic search for the reserved `system` collection, the
  platform wiki and live install map that an agent reads and searches to
  discover its own capabilities (`system::wiki_search` and `system::wiki_read`,
  or `collections::search` with `"collection": "system"`). Without it that
  search matches keywords. The per-entity `_internal_*` collections it once
  built are retired.

Embedders and the `Collection` / `Document` models live in the adjacent
knowledge subsystem; see [knowledge.md](knowledge.md). This subsystem consumes
embedders but does not define them.

## 2. Conceptual model

A `SemanticSearchProvider` row describes one backend. A collection defaults to
`search=None` and needs no vector provider for text storage or lexical search.
When enabled, its `CollectionSearchConfig` names `embedder.provider_id` and
`vector_store_provider_id`, with optional cross-encoder reranking. The owner can
replace or disable this block through the search lifecycle routes; the provider
binding is not an immutable top-level `search_provider_id`. Enabling performs an
inline backfill and can return a collection in `error` state even with HTTP 200.
The explicit semantic query must succeed with `mode_used=semantic`; an `auto`
fulltext fallback is not vector-retrieval acceptance. Internal search reuses the
same machinery for the reserved `system` collection.

```mermaid
erDiagram
    Collection }o--o| SemanticSearchProvider : "search.vector_store_provider_id"
    SemanticSearchProvider ||--|| VectorStore : "constructs"
    Collection }o--o| EmbeddingProvider : "search.embedder.provider_id"
    Collection ||--o| CrossEncoderProvider : "search.cross_encoder.provider_id"
    Collection ||--o{ EmbeddingRecord : "indexed chunks"
    InternalCollectionsConfig ||--|| SemanticSearchProvider : "search_provider_id"
    InternalCollectionsConfig ||--o| Collection : "reserved system collection"
    VectorStore ||--o{ EmbeddingRecord : "stores + ranks"
```

The entities:

- `SemanticSearchProvider` (`primer/model/provider.py`) is `Identifiable` with a
  `provider` discriminator (`SemanticSearchProviderType`: `PGVECTOR`,
  `PGVECTORSCALE`, `LANCE`) and a discriminated `config` union
  (`PgVectorConfig | PgVectorScaleConfig | LanceConfig`); a `model_validator`
  enforces that the config class matches the discriminator.
- `Collection` (`primer/model/collection.py`) carries an optional `search`
  block (`CollectionSearchConfig`), plus `system: bool`.
  Without that block the collection is grep-only.
- `VectorStore` (`primer/int/vector_store.py`) is the backend interface holding
  `EmbeddingRecord` rows keyed by `(collection_id, document_id, chunk_id)`.
- `CrossEncoderProvider` (`primer/model/provider.py`) is a sibling provider row
  for rerankers, referenced from `CollectionSearchConfig.cross_encoder`.
- The `system` collection is a real `Collection` row rebuilt from live state
  by `primer/knowledge/system_collection.py`.

## 3. Architecture patterns implemented

- **Provider pattern (registry + factory).** The SSP entity, the
  `SemanticSearchRegistry`, and the `CrossEncoderProvider` follow the same
  per-row cache + lazy-construct + `invalidate` / `aclose` discipline as the LLM
  and embedding providers. See
  [provider-pattern.md](../architecture/provider-pattern.md). The
  `SemanticSearchRegistry` (`primer/api/registries/semantic_search_registry.py`)
  caches one `VectorStoreProvider` per SSP id and runs slow construction outside
  its `asyncio.Lock`, `aclose()`-ing the race-loser; the cross-encoder cache and
  factory live on `ProviderRegistry` (`primer/api/registries/provider_registry.py`).
- **Storage abstraction.** SSP rows, cross-encoder provider rows, and the
  internal-collections singletons persist through the generic `Storage[T]`
  interface; the registry takes a `Storage[SemanticSearchProvider]` (not the
  `StorageProvider`) at construction. See
  [storage.md](../architecture/storage.md).
- **REST API conventions.** SSP CRUD mounts under `/v1/ssp` via
  `make_crud_router`, with reference-integrity cascade-block on delete and an
  explicit `POST /v1/ssp/{id}/invalidate`. `POST /v1/ssp/_test` (a draft) and
  `GET /v1/ssp/{id}/_test` probe reachability and answer `{ok, error}` with a 200:
  the error text of a draft that does not validate is pydantic's layout WITHOUT the
  input (`draft_error` of `primer/api/routers/_probe_text.py`), because the input of
  a missing field is the whole config dict, database password included, and a probe
  failure goes through `probe_error(exc, config)`, which masks URL credentials and
  the secrets the row holds (`password`, `api_key`) wherever the driver's text prints
  them (defence in depth; a password under 4 characters or a keyless placeholder is
  not masked, `primer.llm._failure.scrub`'s rule). Document search is
  `POST /v1/collections/{id}/search`. See [rest-api.md](../architecture/rest-api.md).
- **Auto-bootstrap.** On Postgres-mode installs the reserved `pgvector` SSP row is seeded first (the authoritative vector default), then the reserved `lance` row, so semantic search works zero-config. The reserved `pgvector` row copies ALL of the app's Postgres settings (schema and pool too, so two installs sharing a database keep to a schema each) and, on every boot, follows them while it still points at the app's own server: a rotated password and new pool settings reach it, and its schema moves only while the schema it is on holds no vector collections (`catalogue_has_collections`), otherwise a warning says where it stays; the operator's tuning is never touched. The internal-collections bootstrap is a
  separate state machine. See [auto-bootstrap.md](../architecture/auto-bootstrap.md).
- **Adjacent subsystem.** Embedders, the prompt registry, the `Collection` /
  `Document` models, and the ingestion pipeline are documented in
  [knowledge.md](knowledge.md).

## 4. Code layout

- `primer/model/provider.py`: `SemanticSearchProviderType`,
  `SemanticSearchProvider`, the config classes (`PgVectorConfig`,
  `PgVectorScaleConfig`, `LanceConfig`), the retained internal
  `VectorStoreProviderType` / `VectorStoreProviderConfig` adapter shapes, and the
  `CrossEncoderProvider` family (`CrossEncoderProviderType`,
  `HuggingFaceCrossEncoderConfig`, `CrossEncoderModel`).
- `primer/model/search.py`: `CollectionCrossEncoder`.
- `primer/model/collection.py`: `CollectionSearchConfig`, the per-collection
  opt-in block, plus `ChunkingConfig`.
- `primer/knowledge/lifecycle.py`: `enable_search`, `disable_search`,
  `search_status`, `validate_search_config`.
- `primer/int/vector_store.py`: the `VectorStore` ABC.
- `primer/int/cross_encoder.py`: the `CrossEncoder` ABC.
- `primer/vector/factory.py`: `VectorStoreProviderFactory.create` dispatches on
  the backend enum (lazy imports keep `lancedb` off the pgvector cold path).
- `primer/vector/pgvector.py`, `primer/vector/lance.py`: the two shipped
  backends.
- `primer/cross_encoder/huggingface.py`: the local `HuggingFaceCrossEncoder`.
- `primer/search/searcher.py`: `CollectionSearcher`, the vector -> CER
  orchestrator.
- `primer/api/registries/semantic_search_registry.py`: `SemanticSearchRegistry`.
- `primer/api/registries/provider_registry.py`: cross-encoder cache + factory,
  and the reserved-id sets (`RESERVED_SSP_IDS = {'lance', 'pgvector'}`,
  `RESERVED_CROSS_ENCODER_IDS = {'huggingface-ce'}`).
- `primer/api/routers/semantic_search.py`: `/v1/ssp` CRUD.
- `primer/api/routers/providers.py`: `CrossEncoderProvider` CRUD.
- `primer/api/routers/knowledge.py`: `POST /v1/collections/{id}/search`.
- `primer/model/internal.py`: `InternalCollectionsConfig`,
  `InternalCollectionsBootstrapStatus`, `INTERNAL_COLLECTION_IDS`.
- `primer/api/routers/internal_collections.py`: the activation / bootstrap /
  search REST surface; bootstrap enables search on the `system` collection
  (`primer/knowledge/lifecycle.py` `enable_search`).
- `primer/knowledge/system_collection.py`: the `system` collection the toggle
  indexes; `primer/toolset/_system_wiki.py` (`wiki_search`, `wiki_read`) and
  `primer/toolset/collections.py` (`search`, `read_document`) are the agent
  tools that read and search it.

## 5. Data model

- `SemanticSearchProvider`: `id`, `provider` (`SemanticSearchProviderType`),
  `config`. `LanceConfig` exposes `path` (required, absolute; the directory is
  created with mode `0o700` on first use), `distance_metric` (default
  `cosine`), `hnsw_m` (16), `hnsw_ef_construction` (64), `hnsw_ef_search`
  (100), and `index_min_rows` (1000). Every config family carries
  `distance_metric` (`cosine`, `l2`, `ip`; default `cosine`): it is the metric
  a NEW collection is created with - `VectorStore.create_collection` resolves
  an omitted `distance` to the provider's configured metric - while an
  EXISTING collection keeps the metric stored at creation time (the store
  raises `ConflictError` naming both metrics on a drift, and the indexing
  path, `primer/knowledge/indexing.py::_ensure_collection`, treats a pure
  metric drift as "keep indexing under the stored metric"; only a dimension
  drift is a `DimensionMismatchError`). Scores are normalised per metric to
  "higher = more similar" (cosine/l2: `1 / (1 + d)`, ip: the inner product),
  so consumers see cosine-like scores on every metric.
  The pgvector / pgvectorscale config family shares `_PgVectorBaseConfig`, which
  exposes `use_halfvec` (default `false`). When enabled, NEW collections are
  created with pgvector's `halfvec` column type (half precision, up to 4000
  dimensions) instead of the standard `vector` type (max 2000); enable it for
  embedding models above 2000 dims, e.g. `text-embedding-3-large` (3072). The
  flag only affects collections created while it is on; existing collections
  keep their original type (tracked per collection, see section 7).
  The family also takes `tls` and `tls_ca`, the same as the storage config
  ([storage](../architecture/storage.md)).
- `Collection`: `description`, `system: bool`, and an optional
  `search` block. There is no required embedder or vector store: a collection
  with `search is None` is grep-only, which is the default.
- `CollectionSearchConfig` (`primer/model/collection.py`): `embedder`,
  `vector_store_provider_id`, optional `cross_encoder`, a `ChunkingConfig`
  (`max_chars`, `overlap`), and the lifecycle-owned `state`
  (`indexing` / `ready` / `error`) with its `error` message.
  `CollectionCrossEncoder` carries `provider_id`, `model`, `top_n`
  (default 100), and `batch_size` (default 32).
- `CrossEncoderProvider`: `provider` (`CrossEncoderProviderType`, only
  `HUGGINGFACE` today), a non-empty `models` list of `CrossEncoderModel`
  (`name` plus optional `max_pair_length`), `HuggingFaceCrossEncoderConfig`
  (optional `SecretStr` token), and a required `Limits` row.
- `EmbeddingRecord` (`primer/model/vector.py`): keyed by
  `(collection_id, document_id, chunk_id)` with `text`, `vector`, and `meta`.
  `chunk_id` is `str(index)` and `meta` carries the document `path`, which a
  move rewrites without re-embedding.
- Internal-collections persistence: `InternalCollectionsConfig` (singleton id
  `_internal_collections_config`; `embedding_provider_id`, `embedding_model`,
  `search_provider_id`, `cross_encoder`, `activated_at`),
  `InternalCollectionsBootstrapStatus` (singleton id
  `_internal_collections_bootstrap_status`), and `IngestFailure` audit rows.
  The five reserved `_internal_*` collections were replaced by the single
  `system` collection, which the regenerator rebuilds from live state; the
  config's toggle now governs vectorisation of that collection only.

## 6. Lifecycle

A document search resolves the collection, picks the SSP-backed vector store, and
runs the pipeline. The fetch size `N` is resolved once so the single retrieval
feeds the optional rerank: no cross-encoder gives `N = k`; a configured
cross-encoder gives `N = max(k, cer.top_n)`
(`CollectionSearcher._resolve_fetch_size`).

```mermaid
sequenceDiagram
    participant Client
    participant Searcher as CollectionSearcher
    participant Embedder
    participant Store as VectorStore
    participant CE as CrossEncoder

    Client->>Searcher: search(query, k)
    Searcher->>Searcher: validate k>0, query non-empty
    Searcher->>Searcher: resolve fetch size N
    Searcher->>Embedder: embed(query)
    Embedder-->>Searcher: query vector
    Searcher->>Store: search(collection_id, vector, N)
    Store-->>Searcher: N candidates (with vectors)
    opt cer configured
        Searcher->>Searcher: trim to top_n
        Searcher->>CE: score(query, docs)
        CE-->>Searcher: relevance logits
        Searcher->>Searcher: replace score, re-sort desc
    end
    Searcher-->>Client: top-k hits
```

Notes on the stages (`primer/search/searcher.py`):

- The cross-encoder is required iff `collection.search.cer` is set; this is
  checked eagerly in `CollectionSearcher.__init__`, so a misconfiguration raises
  `ConfigError` at construction rather than mid-query. CER trims candidates to
  `top_n` before scoring, replaces `SearchResult.score` with the raw logit, and
  re-sorts.
- `k <= 0` and an empty query raise `BadRequestError`.

Provider lifecycle: `SemanticSearchRegistry.get_provider(id)` lazy-resolves the
row (a `${secret:NAME}` password as its `secret_referrer`, [secrets](secrets.md)),
calls the factory, runs `initialize()`, and caches the `VectorStoreProvider`;
`invalidate(id)` and `aclose()` close instances. The `/v1/ssp` router's
`on_update` / `on_delete` hooks call `invalidate`.

Internal-collections lifecycle: there is none beyond the toggle. The
`InternalCollectionsSubsystem` (bootstrap state machine, CDC worker, per-entity
`/search` routes) and `primer/catalog` were removed (D18); `InternalCollectionsConfig`
is the system collection's search toggle, and `POST /v1/internal_collections/bootstrap`
runs `enable_search` on it as the acting admin, writing `activated_at` only once
that start is accepted.

## 7. Persistence

Vector data is physically persisted by the SSP backend:

- **pgvector / pgvectorscale** (`primer/vector/pgvector.py`) persist embeddings in
  Postgres tables. A catalogue table `primer_collections` records
  `{collection_id, table_name, index_name, index_kind, dimensions, distance,
  vector_type}`; `vector_type` (`vector` or `halfvec`, default `vector` via an
  idempotent `ADD COLUMN IF NOT EXISTS` migration) is set from the provider's
  `use_halfvec` flag at create time and then drives the index opclass and the
  put / search codec (`halfvec` values are wrapped as `pgvector.HalfVector`),
  so a collection keeps its type regardless of later flag changes. Creating a
  collection whose dimensions exceed the type's ceiling (2000 for `vector`,
  4000 for `halfvec`) raises `BadRequestError` before any DDL runs.
- **LanceDB** (`primer/vector/lance.py`) persists to an on-disk directory (default
  `~/.primer/vector` for the reserved row). A catalogue table `_primer_collections`
  co-locates with the per-collection tables and records
  `{collection_id, table_name, dimensions, distance, indexed}`. Per-collection
  tables are named `embeddings_<slug>_<hash>` (a slug of the collection id plus a hash of the exact id, `primer/vector/names.py`; a collection made before keeps the table its catalogue row stored) with a PyArrow schema of
  `{document_id, chunk_id, text, vector: FixedSizeList(float32, dims), meta: utf8}`;
  `meta` is a JSON string because Arrow has no open-ended struct type. `put()`
  upserts via `merge_insert` on `(document_id, chunk_id)` and lazily builds an ANN
  index (trying `HnswSq` -> `HnswPq` -> `IvfPq`) once row count crosses
  `index_min_rows`. Every query names the collection's own metric (`distance_type`), so a `cosine` collection ranks and scores by exact cosine whatever the vectors' norm and whether or not the index exists, and `_similarity()` maps the returned distance (`1 - cos`, squared L2, `1 - <a, b>`) to a score that does not shift when the index is built (KN-11, D4: Lance scores moved from `1 - raw/2` of an L2 distance to true cosine). A table with no catalogue row (a crash between the create and the catalogue insert) is replaced by the next `create_collection` (KN-14). Lance's `create_collection` runs single-flight per collection (an in-process `asyncio.Lock` spanning the catalogue check, the `mode="overwrite"` table create and the catalogue insert; the catalogue table's own create takes the same lock under its own key): the loser of a concurrent create would otherwise wipe the winner's table - rows already written into it included - or panic the Rust side of a concurrent dataset create, and two indexing passes of one collection (a search backfill and the single-document write-through indexer) do in fact race on a fresh collection. A `PgVectorStore` whose cached catalogue entry went stale (another process re-created the collection, perhaps at another width) evicts it and resolves once more instead of failing until restart (KN-18). Two callers creating the same new pgvector collection at once both succeed: the loser of the DDL or catalogue-insert race (`UniqueViolationError`, `DuplicateTableError`) reads the winner's row and uses it, and only a row of another dimension or distance is a `ConflictError` (GI-27). A search for more rows than `hnsw_ef_search` (a path-prefix search overfetches up to 500) runs `SET LOCAL hnsw.ef_search = min(k, 1000)` in its own transaction, as pgvector's HNSW scan returns at most that many; the pool applies the GUC (`SET hnsw.ef_search`, or `diskann.query_search_list_size` for DiskANN) in its asyncpg `setup` hook, which runs on every acquire, because asyncpg's release `RESET ALL`s a used connection and a one-time `init` setting would be gone after the connection's first use, leaving every search at pgvector's stock 40 (GI-29, review 3.2); `initialize()` still expires the pool's earlier connections, which had skipped the vector codec. `hnsw_m` (2 to 100), `hnsw_ef_construction` (4 to 1000 and at least `2 * hnsw_m`) and `hnsw_ef_search` (1 to 1000) are checked at the save door, REST `422 hnsw_out_of_range` and the system tools' `CrudGuards.validate` (`hnsw_bound_violation`, GI-22); rows saved before are still read. Whether pgvectorscale can build `diskann (vector halfvec_cosine_ops)` (GI-30) is not settled by the code: `tests/vector/test_pgvectorscale_diskann_halfvec_live.py` asks a database that has the extension (skipped without one) and fails with the reason if it cannot.

The provider rows, cross-encoder rows, and internal-collections singletons persist
through the generic `Storage[T]` interface with no special semantics.
`AppConfig.vector_store` no longer exists; operators configure backends at runtime
via `POST /v1/ssp`. The legacy top-level `vector_store:` YAML key that shipped in
`config.example.yaml`, the docker entrypoint, the release workflow and the e2e
bring-up script is gone as well: `AppConfig` used to parse it with
`extra="ignore"`, so the block parsed into nothing and was silently dead.

**The vector default (C2 ruling A).** Selection is deterministic:
when the app runs against Postgres (`db.provider: postgres`), first-boot
bootstrap seeds the reserved pgvector semantic provider row
(`primer.bootstrap.defaults.RESERVED_PGVECTOR_SSP`, id `pgvector`) from the
app's own connection settings, so a fresh Postgres-mode install has the
authoritative pgvector backend out of the box. The row takes the app's `tls`
and `tls_ca` and follows them while the app sets `tls`; an unset app setting
never clears the row's own. Embedded-SQLite mode has no
Postgres to point at, so the step is a no-op there and the Lance SSP (id
`lance`, extra-gated on `lance`) remains the default. Both reserved rows are
skipped, never clobbered, when they already exist. If the selected pgvector
backend is unreachable the bootstrap step raises an actionable
`ConfigError` naming the host/port/database and the `CREATE EXTENSION`
remediation; there is no silent fallback to Lance. The release workflow's
boot smoke asserts the active provider type (the reserved `pgvector` row
exists with `provider == "pgvector"`), not merely a healthy process.

**Legacy `vector_store` migration.** A config file that still carries the
top-level `vector_store:` block is captured by the loader
(`primer/cli.py::_load_config`, into `AppConfig.legacy_vector_store`, with a
loud stderr notice) and migrated at first boot:
`BootstrapRunner._ensure_pgvector_ssp` translates the block's pgvector
connection settings into the reserved pgvector row (the only supported
legacy `provider` value; anything else, and an unreachable target, raise an
actionable `ConfigError`) and logs a one-line deprecation WARNING naming the
legacy key and the replacement. Operators should remove the block and
register providers via `POST /v1/ssp` instead.

## 8. Public surfaces

REST:

- `/v1/ssp`: `SemanticSearchProvider` CRUD via `make_crud_router`
  (`primer/api/routers/semantic_search.py`). `DELETE` returns 409 when a
  `Collection` still references the SSP; `POST` / `DELETE` on the reserved id
  `lance` return 409 / 403; `POST /v1/ssp/{id}/invalidate` returns 204.
- `/v1/cross_encoder_providers`: `CrossEncoderProvider` CRUD plus
  `GET /v1/cross_encoder_providers/{id}/models` (`primer/api/routers/providers.py`).
- `POST /v1/collections/{id}/search`: document search; resolves the store via
  `SemanticSearchRegistry.get_store(coll.search_provider_id)` and calls
  `VectorStore.search` directly. Note: this path does not yet run
  `CollectionSearcher`, so per-collection `Collection.search` (CER) settings
  do not affect external clients today.
- `/v1/internal_collections/config` (PUT / GET / DELETE; `GET` answers 404 when
  the subsystem is not configured, or `200 {"configured": false}` with
  `?allow_missing=true`, which is how the console asks: the browser logs every 404
  fetch as a red console error even when it is the expected "off" state),
  `POST /v1/internal_collections/bootstrap`, and
  `GET /v1/internal_collections/bootstrap/status` plus per-entity search routes
  (`primer/api/routers/internal_collections.py`).

Agent-facing tools: the `system` toolset exposes seven SSP CRUD tools
(`create_semantic_search_provider` ... `invalidate_semantic_search_provider`,
`primer/toolset/system.py`). Discovery is the `system` collection, read and
searched with `system::wiki_search` / `system::wiki_read` or the `collections`
toolset's `search` / `read_document`: by meaning once internal search is on, by
keyword before. There is no `search` toolset; the per-entity search routes are
admin-only REST, not agent tools.

Python: `CollectionSearcher` (`primer/search/searcher.py`), the `VectorStore` and
`CrossEncoder` ABCs, and `SemanticSearchRegistry`.

## 9. Internal contracts

- **`VectorStore` ABC** (`primer/int/vector_store.py`): `create_collection`
  (idempotent; sanitises ids to `[A-Za-z0-9_-]`; conflicting dimensionality
  raises `ConflictError`), `put` (upsert on the composite key), `search`
  (top-`k`, scores normalised so higher = more similar but only comparable within
  one result list), `search_by_meta`, `get`, `delete`, `drop_collection`.
- **`CrossEncoder` ABC** (`primer/int/cross_encoder.py`): `list_models` and
  `score(model, query, documents, batch_size=32)` returning one score per
  document in input order. Scores are explicitly backend-relative (raw logits for
  sentence-transformers / bge; sigmoided `[0,1]` for hosted Cohere / Jina), usable
  only to sort or threshold within one call. `aclose()` is a default no-op.
- **Distance / normalisation contract**: every shipped embedder L2-normalises its
  output (HuggingFace and OpenAI adapters), so cosine ranking is well-defined.
  See [knowledge.md](knowledge.md) for the embedder prompt registry.
- **Asymmetric retrieval**: the search lifecycle embeds with
  `task_type='retrieval_document'` on ingest and `'retrieval_query'` on search
  so a model gets its family's instruction prefixes (`primer/embedder/_prompts.py`).
- **SSP registry race contract**: `get_provider` constructs outside the lock;
  concurrent gets for the same id may build twice but only one wins the cache and
  the loser is `aclose()`-ed.
- **Reserved ids**: `RESERVED_SSP_IDS = {'lance', 'pgvector'}` and
  `RESERVED_CROSS_ENCODER_IDS = {'huggingface-ce'}`
  (`primer/api/registries/provider_registry.py`) gate the router create / delete
  paths.

### Use grants on search providers (access control, Phase 4)

The embedding, cross-encoder and vector store providers of a collection's `search` block are grantable infrastructure.
Enabling search needs use of all of them by the owner (else the existing not-registered 409), and every search needs it
by the person searching (`primer/knowledge/search_use.py`): REST answers 409 and points to grep and the tree, the
`collections` tool falls back to fulltext on `auto` and refuses `semantic`. Background indexing is not a use of its own.
See [access control](../architecture/access-control.md).

## 10. Testing patterns

- `tests/search/test_searcher.py` drives `CollectionSearcher` against
  `_FakeEmbedder` / `_FakeVectorStore` / `_FakeCrossEncoder`: construction guards
  (cer-without-cross-encoder raises), arg validation (`k<=0`, empty query),
  vanilla passthrough, and CER score replacement and overfetch.
- `tests/cross_encoder/test_huggingface.py` covers the local reranker: constructor
  guards, `list_models`, scoring (empty-docs short-circuit, unknown model, lazy
  load + cache, score order, size-mismatch `ProviderError`).
- `tests/api/test_semantic_search.py` and `test_semantic_search_registry.py` cover
  the `/v1/ssp` CRUD round-trip (redacted secrets, invalidate 204) and the
  registry cache / invalidate / aclose / race-loser triad;
  `tests/api/test_ssp_lance_router.py` asserts the reserved-`lance` 409 / 403
  guards; `tests/api/test_collection_reference_validation.py` covers unknown-SSP
  404 and immutable-`search_provider_id` 422.
- `tests/vector/test_lance.py` (`pytest.importorskip('lancedb')`) exercises the
  Lance lifecycle, catalogue, CRUD, search, the lazy index-build threshold,
  apostrophe escaping, and `maintain_indexes`.
- `tests/catalog/*` test the `SemanticCatalog` lower layer against fakes;
  `tests/test_internal_collections.py`, `tests/api/test_internal_collections.py`,
  and `tests/e2e/test_internal_collections*.py` cover the live CDC + bootstrap
  path. `tests/e2e/test_lance_ssp_collection_search_journey.py` walks a full
  SSP -> Collection -> embed -> search journey.

## 11. Historical decisions

- **The vector-store backend was promoted from a single `AppConfig.vector_store` field into a CRUD-able `SemanticSearchProvider` entity with a per-row registry.** Why: operators need to manage multiple backends at runtime and scope each collection to one, which a process-wide config field could not express. Spec: docs/superpowers/specs/2026-05-24-semantic-search-subsystem-design.md.
- **`Collection.search_provider_id` was made required and immutable after create, with delete reference-blocked at 409 rather than cascaded.** Why: mutating the binding would silently strand the existing vector index, and cascade-delete would destroy collections and their documents. Spec: docs/superpowers/specs/2026-05-24-semantic-search-subsystem-design.md.
- **LanceDB shipped as a third embedded backend and was reserved under the auto-bootstrapped id `lance`.** Why: it offered a zero-config, single-node, sub-30MB-footprint vector store (backup is copying a directory) so semantic search works out of the box. Spec: docs/superpowers/specs/2026-05-25-lance-ssp-design.md.
- **LanceDB's `meta` column was stored as a utf8 JSON string and `search_by_meta` fell back to a Python-side linear scan.** Why: Arrow has no open-ended struct type and LanceDB 0.30.2's `json_extract` requires a LargeBinary column, so SQL-level filtering on the utf8 column was unavailable. Spec: docs/superpowers/specs/2026-05-25-lance-ssp-design.md.
- **The two retrieval techniques were composed in the fixed order vector then cross-encoder then MMR, with the composition hard-coded.** Why: the reranker needs a relevance-rich pool while MMR diversifies an already-relevant pool, so reversing would waste reranker compute on diverse-but-irrelevant items. Spec: docs/superpowers/specs/2026-05-05-mmr-cross-encoder-reranking-design.md.
- **Cross-encoder scores were returned as raw logits and documented as backend-relative, with the cross-encoder required at `CollectionSearcher` construction.** Why: different rerankers normalise differently so a uniform scale would invent meaning, and failing fast surfaces a typed `ConfigError` pointing at the offending collection rather than an opaque mid-query error. Spec: docs/superpowers/specs/2026-05-05-mmr-cross-encoder-reranking-design.md.
- **MMR L2-normalised vectors on the fly rather than trusting the vector store's distance metric.** Why: the orchestrator does not know which metric the backend ranks under, so normalising both query and candidate vectors makes cosine well-defined across pgvector, Lance, and future backends. Spec: docs/superpowers/specs/2026-05-05-mmr-cross-encoder-reranking-design.md.
- **The default reserved cross-encoder is `cross-encoder/ettin-reranker-17m-v1` rather than the spec's `BAAI/bge-reranker-v2-m3`.** Why: a 17M-parameter model keeps the zero-config download and memory small, where the bge model is about 2.3GB. It reads English only; a multilingual reranker is the operator's choice. Spec: docs/superpowers/specs/2026-05-05-mmr-cross-encoder-reranking-design.md.
- **The self-describing catalog reused the existing `Collection` / embedder / vector-store plumbing as `system=True` rows instead of a parallel index.** Why: it avoids divergent embedding pipelines and lets future CER apply to the catalog for free by toggling `Collection.search`. Spec: docs/superpowers/specs/2026-05-08-semantic-catalog-design.md.
- **The `InternalCollectionsSubsystem` and `primer/catalog` were deleted (D18).** Why: nothing wrote to the per-entity indexes any more, so the four `/search` routes answered `[]`; the system collection and its search lifecycle replaced them. The config row stays as the system collection's search toggle.
- **The five reserved `_internal_*` collections were replaced by one system collection.** Why: indexing the platform's own entities no longer needs a separate subsystem with its own namespaces and toolset. The system collection is a normal wiki that agents read and grep through the ordinary collections tools, and it needs no embedder to be useful.
- **MMR was removed.** Why: the v2 collection model has no field that can express it, and an unreachable-but-tested code path is worse than a deleted one. Cross-encoder reranking survives because the search block still carries it.

The [collection-search runbook](../../wiki/runbooks/enable-collection-search.md) records current provider-use preconditions, owner-only enable/disable, their required generated-tool gates and durable semantic verification. The [ingestion runbook](../../wiki/runbooks/ingest-a-knowledge-base.md) covers the separate full-access ZIP import gate and real body readbacks.
