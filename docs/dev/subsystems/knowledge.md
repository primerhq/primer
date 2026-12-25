# Knowledge

## 1. Purpose

The knowledge subsystem stores reference material and optionally makes it searchable by meaning. A `Collection` is a tree of pure-text documents addressed by slug paths, useful at once: reading, listing and grep need no embedder or vector store. Semantic search is an opt-in block on a collection. One system-owned collection, `system`, describes the platform to its own agents: a live map of this install plus the platform wiki.

## 2. Conceptual model

A `Document` (`primer/model/collection.py`) is a node in one collection's tree: `collection_id`, optional `parent_id`, `slug`, a `path` derived from the slug chain, an optional `title` and `meta`. **The body is not on the row.** It lives only in the content store, keyed by `(collection_id, path)`; a row with no content row is not a document and is neither served nor listed.

- `CollectionSearchConfig` turns semantic search on: embedder, vector store, optional cross encoder, chunk sizes, and `state` (`indexing`, `ready`, `error`). `None` means grep only.
- `CollectionSource` mirrors a git repository into the collection. The kind is set at creation and cannot change. A read-only source's documents change only through a sync: every document write door refuses them.

```mermaid
erDiagram
    Collection ||--o{ Document : "holds"
    Document ||--o| Document : "parent of"
    Document ||--|| ContentRow : "body in content store"
    Collection ||--o| CollectionSearchConfig : "optional search"
    Document ||--o{ EmbeddingRecord : "chunks when search is on"
```

## 3. Architecture patterns implemented

- **Transactional pairing:** entity row and content row commit or roll back together.
- **Derived state:** `path` follows the parent chain and chunk metadata follows `path`, so a move rewrites metadata, never re-embeds, and keeps document ids.
- **Explicit indexing:** nothing is embedded until search is enabled; a failure leaves a partial index and an `error` state.
- **Degrade with a pointer:** a refusal says what would work. A semantic query on a grep-only collection is a conflict naming the other modes; a missed read lists the siblings it did find.

## 4. Code layout

| Path | Responsibility |
|---|---|
| `primer/model/collection.py`, `wiki.py` | `Collection`, `Document`, search and source config, `WikiStamp` |
| `primer/knowledge/tree.py`, `document_service.py` | The tree write chokepoint and the path-addressed service |
| `primer/knowledge/grep.py`, `splitter.py`, `importer.py` | Line search, heading-aware chunking, zip import |
| `primer/knowledge/indexing.py`, `indexing_jobs.py`, `lifecycle.py` | Indexing, the backfill task registry and per-collection lock, enable, disable, purge |
| `primer/knowledge/git_source.py`, `checks.py` | Git sync and push, the create and update checks |
| `primer/knowledge/system_collection.py`, `wiki/` | The `system` collection: live map, wiki build, stamp |
| `primer/api/routers/knowledge.py`, `primer/toolset/collections.py`, `_system_wiki.py` | Routes, the `collections` toolset, the wiki tools |

## 5. Data model

### Collections

- **`system` flag.** Documents of a system collection are read-only on every user door and the collection cannot be deleted; an admin may still edit its description. The flag is the platform's: a client create that sets it or an update that changes it (omitting it counts) is refused, by `check_collection_system_flag` for both the route and the tool. A whole-row update never changes any collection's `search` block, and its owner-only routes refuse a system collection.
- **Ids.** A new id must be a slug (`[a-z0-9._-]+`, not `.` or `..`) and must not be `system` or start with `_internal_` (`check_collection_id`, 422). Boot writes its collections straight to storage and is exempt. Rows stored under a reserved id by older installs stay usable; there is no migration.
- **`Document` slugs.** The model accepts `[a-z0-9._-]`; the API enforces `[a-z0-9-]`; the system-collection writer skips that check because entity ids are what users search by.

### Git source

Fields (`CollectionSource`): `url`, `branch`, `subdir`, `include` (default `**/*.md`), `layout` (`files` or `wiki`), `secret_id`, `refresh_minutes` (at least 5), `writable` with a required `push_mode` (`direct` or `pull_request`), `reserved_prefixes`, and a platform-owned `state` (last commit and sync, `status`, `error`, `pending_changes`; client copies are dropped).

- The model validates url and branch: https, ssh or scp-like forms, no password or token in an https URL (use `secret_id`), no option-looking or remote-helper forms; local paths need `PRIMER_GIT_ALLOW_LOCAL_URLS=1`. Every code path that builds a source runs it.
- Git subprocesses get url and branch as arguments behind `--`, never recurse submodules, and may only use https and ssh (plus `file` under the local-URL setting). Messages are redacted, so secrets never reach a response, a log or `state.error`.
- `layout=wiki` is reserved for the `system` collection (422, refused again at sync time). It rebuilds that collection and has no push.
- `reserved_prefixes` names paths the platform generates itself: a sync neither imports, rewrites nor deletes them, and a push never sends them.
- `next_fire_at` arms the next scheduled sync and is never set by a client: the hooks arm it when `refresh_minutes` changes, clear it when the schedule or source goes, and keep it otherwise, so a whole-row update cannot null it.

### Wiki stamp

`WikiStamp` is one row (`system-wiki`) with the `app_version` and `content_hash` of the build that last wrote the platform wiki, plus up to 20 `superseded` hashes.

## 6. Lifecycle

### Search

Enabling (`PUT .../search`) validates the providers first (a conflict names an unregistered one), then answers at once with `indexing`; the backfill runs in the app-owned `IndexingJobs`, and the caller polls until `ready` or `error`. Re-issuing the same config retries; a different config while running is a conflict.

- Changing the embedder or vector store drops the old namespace first and re-embeds everything.
- One backfill per collection. `enable_search`, `disable_search` and purge take the registry's per-collection lock and re-read the row inside it, so a concurrent disable cannot miss a backfill being started.
- **Disable always succeeds**, even with the provider gone, so a collection cannot get stuck on.
- A backfill removes chunks of documents that are gone and replaces each document as soon as its vectors exist, so a failed run keeps finished work. Replacement order belongs to `VectorStore.replace_document`: a failed write never leaves a document with no chunks (pgvector uses one transaction).
- `index_document` and `remove_document_index` are serialised per `(collection, document)` in-process; indexing re-reads the body after embedding and runs again if it changed.
- A run cancelled by shutdown or client disconnect writes `error` with an interruption message, and boot resumes it (`recover_interrupted_indexing`); a real failure is not resumed. Several processes resuming is wasted work, not corruption.

A write indexes the new body, a delete unindexes every removed document, a move rewrites chunk paths, and a zip import writes first and runs one batched pass.

### Git sync and push

A sync and a push of one collection share a lock (`get_sync_lock`); a second one gets 409. It is per process: scheduled syncs are single-flight through their claim lease, but two manual syncs from two processes can overlap.

- Every planned push path is checked to stay inside the cached clone and outside `.git`, and the whole plan is validated before any file changes.
- A sync reads bodies from git objects, never from the working tree; symlinks and other non-regular entries are skipped.
- A wiki-layout sync runs the boot's own system-collection rebuild and records the commit only if the build is complete.
- Pull requests are supported for `github.com` remotes.

The cache lives under the server's data directory (`git-collections`, one directory per collection).

### The system collection

`regenerate_system_collection` runs at boot in two isolated passes, so one failing does not block the other. The **live map** (`this-install/`) is written whatever the stamp says, and pages for entities that are gone are pruned (it re-checks storage before deleting one created meanwhile). The **platform wiki** (hand-written and generated reference pages) is written only when the stamp allows.

A build with no hand-written pages, or missing any built-in toolset, is **degraded**: it never claims the stamp and never deletes stored pages. A malformed page is logged and keeps the stored wiki.

**Stamp rules** (`primer/knowledge/wiki/stamp.py`). Pods of different builds run side by side, so `decide` answers `write`, `same`, `older` or `superseded`: a higher app version writes, a lower one does not; at the same version a new hash writes, the stored hash is `same`, an already replaced hash never writes again. `claim` is one `patch_if` guarded on the hash and version it read, so of racing pods each replaces exactly the stamp it saw. A writer checks `still_mine` between pages and stops if replaced. `same` still converges missing pages and prunes, because a pod may have died half way. Known limit: rolling back to an earlier build of the same version keeps the later wiki.

The boot records the wiki repository (`$PRIMER_WIKI_REPO_URL`, default the `primer-wiki` repository) as the collection's read-only, manual git source with the `reference` and `this-install` prefixes reserved. **Boot never syncs.** It builds from the commit in `state.last_commit` if the cache holds it (so a restart does not undo a fetch), else from the bundled copy (`PRIMER_WIKI_DIR` overrides the folder) and resets the state to never synced.

Live-map writes coalesce: an entity's page is written at once, and its index pages rebuild 250 ms after the last change (`system_collection.settle()` forces them; shutdown calls it).

## 7. Persistence

Entity rows use `Storage`; bodies use the content store, whose `UNIQUE(collection_id, path)` turns a sibling slug collision into a conflict (see [storage](../architecture/storage.md)). Vectors live in the collection's `SemanticSearchProvider` namespace, keyed by `(collection_id, document_id, chunk_id)`; `chunk_id` is `str(index)` and nothing else.

## 8. Public surfaces

| Surface | Purpose |
|---|---|
| `GET /v1/collections/{id}/docs` | Read one document (`path`) or walk the tree (`parent`, `depth`) |
| `POST`, `PATCH`, `DELETE /v1/collections/{id}/docs` | Create, update body or title, delete (optionally `recursive`) |
| `POST /v1/collections/{id}/docs/move` | Move a node and its subtree |
| `/v1/collections/{id}/documents` | The same documents addressed by path (read, create or replace, delete, move) |
| `GET /v1/collections/{id}/grep` | Regex line search (limits below) |
| `POST /v1/collections/{id}/import` | Import a zip as a tree |
| `PUT`, `GET`, `DELETE /v1/collections/{id}/search` | Enable, poll, disable semantic search |
| `POST /v1/collections/{id}/search` | Semantic search |
| `POST /v1/collections/{id}/sync`, `/push` | Git fetch now; commit and push pending documents (403 read-only, 409 non-fast-forward) |
| `collections` toolset | `collections_list`, `collection_tree`, `read_document`, `search` and the document writes |
| `system` toolset | `sync_collection`, `push_collection`; collection create and update accept `source` |

Writes to a system collection are 403 on all of these. The generated route tools for enabling search and importing a zip have a default approval policy that is **off** until an operator enables it.

**Grep limits** (`primer/knowledge/grep.py`): the pattern is at most 1,000 characters, parsed and capped by the shared user-regex rules ([modularity](modularity.md)), compiled once and run off the event loop; 10 s per call and 2 s per line search. A refusal is a 400 naming the cause.

**Import limits** (`primer/knowledge/importer.py`): 32 MiB archive (checked while reading), 10,000 entries and 128 MiB uncompressed (checked before anything is written, counting bytes actually inflated), 1 MiB per body (that entry is rejected, the rest import), and entry names that slugify to nothing are refused. A dimension mismatch in the index pass is 422; any other indexing failure leaves the rows and reports `index_failed`.

**Listing** documents returns path order without reading bodies, at most 1,000 per page with `truncated` and `next_after_path`.

### Wiki tools

`wiki_read` takes a `path` (`""` is the table of contents), optionally with a `#anchor` section, `offset`, `limit` and `pattern`, and returns `path`, `title`, `summary`, `kind`, `body`, `children` and `audience`. Line numbers count the summary line stored first. A missing page lists the siblings; a missing anchor lists the anchors. `wiki_search` searches only the `system` collection (modes `auto`, `semantic`, `fulltext`, `literal`; limit 1 to 50) and leaves out `this-install/` unless asked. Both are core-kit tools for users.

### Wiki page format

`docs/wiki` is the only authored input: one page per `.md` file, a folder's page is its `index.md`, names match `[a-z0-9-]+`. Frontmatter needs `title` and `summary` (160 characters); `audience`, `tools`, `related`, `order` and a `runbook` block are optional; other keys are errors, and the body starts without a `# ` heading (the build adds it). A `runbook` block needs `kind`, `does`, `inputs` and `outputs`; its `invokes` targets must be runbooks and its part anchors must exist. The build adds section listings, the runbook index, a by-purpose table in `purpose-map`, links and reference pages under `reference/tools/<toolset>/<tool>` (two entries for one path is an error). `primer.knowledge` must not import `primer.toolset`: reference pages read tools through `ToolEntryView`.

## 9. Internal contracts

- **Writes go through `DocumentTreeService`** (`tree.py`), one transaction for entity and content rows. A move and delete use guarded `patch_if` writes and re-read the subtree inside the transaction, so a concurrent edit is not overwritten and a child created meanwhile is a conflict (409, retry), not an orphan.
- **The flat `/v1/documents` CRUD cannot move a document** (`path`, `slug`, `parent_id`, `collection_id` are refused), and its delete removes the content row first, so no path stays taken.
- **Delete and move reach the vector store from both document surfaces**, after the transaction, best effort.
- **The platform writes the system collection through the service, not the API**, because the 403 guards users.

### Deleting a collection

`purge_collection` (`lifecycle.py`) runs **before** the row is deleted, for the route and the tool, so a failure leaves something that can be deleted again: drop the vector namespace; delete documents and bodies 200 per transaction; drop the namespace again and recheck, up to 3 rounds (an ongoing writer gets 409); delete leftover content rows; then the row. Dropping the namespace **fails closed** (502): only "nothing to drop" is tolerated, because leftover chunks would resurface under a reused id. For a broken vector store, disable search first, then delete. A write landing between the last check and the row delete can leave a document under a freed id; that window is open. A system collection cannot be deleted.

### Access

A collection is owned; a document has no access of its own and is checked against its collection on every door: read to list, read, grep and search; full to write, move, delete and import; owner to delete the collection, share it and toggle search. A collection the caller cannot read answers not found. Routes, the flat `/v1/documents` router and the tools use one rule. `system` is public and stays public; `_internal_*` are admin only; `this-install/` lists only public entities. Platform writers patch their own fields (`row_writes.py`) so they never undo a sharing change. Semantic search also needs use grants on the embedder, vector store and cross encoder ([semantic-search](semantic-search.md), [access control](../architecture/access-control.md)); grep and the tree never do.

## 10. Testing patterns

- Tree behaviour runs on a real SQLite provider, because the pairing and the unique constraint are what is tested.
- The wiki has golden tests of the build (`tests/knowledge/wiki/`), content checks over the fetched sources (`tests/docs/test_wiki_coverage.py`: every tool has a reference page, every example validates against live schemas, no unresolved link), page specs a new page must add (`tests/docs/_wiki_specs.py`, modules in `wiki_specs/`; print a page head with `python -m tests.docs._wiki_specs <path>`), and runbook checks (`tests/docs/test_runbook_pages.py`).
- Claims racing on the stamp need Postgres (`tests/storage/test_wiki_stamp_postgres.py`); SQLite's one connection cannot overlap them.

## 11. Historical decisions

- **One body location.** Bodies once lived in document metadata and in the vector table; a clean break moved them to the content store.
- **Text only.** Binary conversion was removed with its optional dependency; convert files before they arrive.
- **One system collection** replaced five reserved internal collections and their search toolset, so platform self-description uses the ordinary tools.
