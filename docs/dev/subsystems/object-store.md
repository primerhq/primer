# Object store

## 1. Purpose

Artifacts are the files that messages carry: media from a channel, files a person attaches to a session message, and
files an agent attaches to `inform_user` or `ask_user`. This page covers where they are written (database, shared folder
or S3 bucket), how a file is found again after the store was switched, and the rules that keep a store from being
deleted or moved while it still holds files.

## 2. Conceptual model

- A message part holds an `artifact_id`, never the bytes. The agent loop loads the bytes when the turn runs
  (`hydrate_prompt_parts`), a channel adapter when it sends (`hydrate_media_dicts`). A part whose file is gone is sent
  as the text `[attachment unavailable: <mime type>]`, because a provider would refuse an image without a source on
  every later turn.
- A **provider row** (`ObjectStoreProvider`) names a kind (`db`, `filesystem`, `s3`) and its config. The reserved
  row `artifact-storage-default` is the database store and must stay `db`.
- The **active store** (one row, `_active_object_store_config`) is where new files go: [files kept with a workspace](stored-files.md)
  (`get_files()`) and, once an admin has selected a store (`chosen`), message attachments (`get_default()`). Until then,
  and without the row, attachments go to the reserved default. It is read on every write and never cached, so every process sees a
  switch at once.
- A **location record** (`ArtifactLocation`, same id as the artifact) says which provider holds a file outside the
  database. A file without a record is in the database and is read there directly, not through the reserved row, so a
  broken row cannot hide the old files.

```mermaid
flowchart LR
    Put["put"] --> Active["active store row"]
    Active --> Store["backend"]
    Store --> Record["location record"]
    Record --> Recheck["provider row read again"]
    Get["get / delete"] --> Lookup["record by artifact id"]
    Lookup -->|record| Store
    Lookup -->|no record| Db["database store"]
```

## 3. Architecture patterns implemented

- [Provider pattern](../architecture/provider-pattern.md): config union, factory (`build_object_store`) and
  registry.
- [Storage](../architecture/storage.md): four tables. `artifactlocation.provider_id` is indexed in both databases, so
  counting what a store holds is one index read. The active store is changed with compare-and-set.
- [REST conventions](../architecture/rest-api.md): `make_crud_router` with checks before each write. The checks live in
  `primer/object_store/checks.py` and raise `EntityCheckError`; routes and system tools translate the same error.
- [Auto-bootstrap](../architecture/auto-bootstrap.md): every process seeds the reserved row at start; a new install
  also gets the local folder store, which the first-boot bootstrap creates (section 7).
- [Modularity](modularity.md): S3 needs the `s3` extra; the slim and the full image have it.
- Changes of a provider row reach every process over the invalidation bus.

## 4. Code layout

| Path | What it holds |
|------|---------------|
| `primer/model/artifact.py`, `primer/model/providers/object_store.py` | the rows and configs |
| `primer/int/object_store.py` | the `ObjectStore` interface |
| `primer/object_store/routing.py` | `RoutingObjectStore`, what every consumer gets |
| `primer/object_store/db.py`, `filesystem.py`, `s3.py` | the backends |
| `primer/object_store/active.py`, `probe.py`, `checks.py` | switch, live test, write checks |
| `primer/api/registries/object_store_registry.py` | live stores and their leases |
| `primer/api/routers/object_store.py` | the routes |
| `primer/api/_app_lifespan_phases.py` | the seeding and the check at start |
| `primer/toolset/_system_object_store.py` | test, get active, set active |
| `web/src/features/platform/intelligence/` | `ProvidersPage.tsx` and the selector in `ActiveConfigBars.tsx` |

## 5. Data model

| Kind | Config | Where the bytes are | Record |
|------|--------|---------------------|--------|
| `db` | none | `Artifact` rows, base64 | none |
| `filesystem` | `root`, an absolute path | `<root>/<2 hex>/<2 hex>/<id>` and `<id>.json` with type, name and size | one per file |
| `s3` | `bucket`, `prefix`, `endpoint_url`, `region`, `addressing_style`, `access_key`, `secret_key` | the object `<prefix><id>` | one per file |

- Ids are `artifact-<12 hex>` in the database and `artifact-<32 hex>` elsewhere, so they never collide.
- In S3 the file name is stored percent-encoded in the object's metadata and shortened when it would pass 2 KB; the
  extension stays. A prefix that should act as a folder ends with `/`.
- An empty `endpoint_url`, `region` or key counts as not set. The region is then `us-east-1`.

## 6. Lifecycle

**Put.** Read the active store, write the bytes, write the record, then read the provider row again. If the row is gone
or now points somewhere else, the put removes what it wrote and fails with a 409; a retry goes to the store that is
active now. A store that cannot be opened fails the put; it never falls back to the database. Any failure or cancel
after the bytes were written removes them.

**Get and delete** follow the record, also when another store is active. When the recorded provider no longer exists, a
get answers nothing and a delete does nothing, and both are logged. A delete removes the bytes first and the record
second, so a failed delete can be tried again.

**Switch** (`set_active_object_store`). The new store is tested with a real write, read and delete (20 s in total),
then its row is read again, then the setting is written with compare-and-set. A switch moves no files. The test runs in
one process only; the others meet the store at their next put.

**Edit of a provider row.** Every process drops its live store. A store that is still in use stays open until the last
call returns it (see leases in section 9).

**Start.** Each process checks every filesystem store in the background, 30 s each, and logs an ERROR
`object store <id> (filesystem, root <root>) is not usable in this process: <reason>` for the ones it cannot use. The
check never holds up or fails the start.

**Known limits.** A provider deleted in the moment between a put's last read and its answer can still leave a file
nobody can find. Temporary files (`.<id>.<hex>.tmp`) of a crash during a write are not cleaned up. The root marker does
not say which install made it, so two installs pointed at one folder both accept it.

## 7. Persistence

Rows and records are in primer's database, the bytes where section 5 says. primer never lists the folder or the bucket:
what a store holds is the number of its records.

**A shared folder on Kubernetes.** Every API and worker pod must mount the same volume at the same path. A pod without
it refuses the store. Until that volume exists, keep the active store on `db`.

1. Create one claim, for example `primer-artifacts`. `ReadWriteMany` when pods run on more than one node.
   `ReadWriteOnce` (such as the k3s `local-path` class) is enough while every pod runs on one node; change it before you
   add a second node.
2. Mount it at one path in the API deployment and in every worker deployment, for example
   `/var/lib/primer/artifacts`, and roll them out.
3. Register the store with `POST /v1/object_store_providers`:
   `{"id": "fs-artifacts", "provider": "filesystem", "config": {"root": "/var/lib/primer/artifacts"}}`. This writes the
   marker file `.primer-artifact-root` into the volume.
4. Check that every pod sees the marker: look for the file in each pod, or restart them and look for the ERROR line of
   the start check. The `_test` route only checks the pod that answers it.
5. Select it with `PUT /v1/object_store_active_config`. To go back, select `artifact-storage-default`, and keep the
   volume mounted for as long as the store holds files.

**S3 on Kubernetes** needs no volume, only the `s3` extra and a route to the bucket in every pod. A row without keys
uses each pod's own credentials (environment, shared files or a role), so give them to every deployment.
A server that dies in the middle of a large upload leaves parts in the bucket that no one can read but AWS bills for: add
a lifecycle rule to the bucket that removes incomplete multipart uploads after a day.

**The local store on a new install.** The first-boot bootstrap creates a filesystem store `object-store-local` whose
root is `<home_dir>/objects`, the home defaulting to `~/.primer`, and makes it the active store with `chosen: false`.
While `chosen` is false message attachments stay in the database: the store is ready for the admin to pick, and picking
it (a `PUT /v1/object_store_active_config`, or the system tool) moves no existing files. When its
folder is gone, primer starts an empty one and logs a warning: new files work, and the files kept there before cannot be
read until the old folder is back. Only this store does that, so its id and folder
are reserved (`object_store_local_is_reserved`); a folder store an admin made refuses instead, since its folder is a shared
volume that is not mounted. The marker file says when a folder was started empty, so every process and every restart knows. Several machines need the same folder on a shared
volume, or S3: the compose stack mounts the named volume `primer-objects` at the store's root inside the container. A
database backup does not contain a folder store's files: back up the database and the folder together.

**Problems an admin can see.** Every server checks its folder stores at start and every hour (`watch_filesystem_object_stores`)
and keeps what it finds as `ObjectStoreHealth` rows, one per store, host and problem: `unusable`, `started_empty` or
`not_on_a_volume` (the folder is on the container's own disk). A finding that is not found again goes away after 3 hours,
a folder that was started empty after 7 days.

## 8. Public surfaces

**Routes** (under `/v1`):

| Route | Notes |
|-------|-------|
| `/object_store_providers` | CRUD and `find` |
| `GET /object_store_providers/_types` | the form fields per kind |
| `POST /object_store_providers/_test` | tests an unsaved draft, and prepares a new folder first |
| `POST /object_store_providers/{id}/_test` | tests a saved row and prepares nothing (the local store may start its folder again) |
| `GET`, `PUT /object_store_active_config` | the active store |
| `GET /object_store_health` | admin only: which machine has a problem with which folder store |

Both tests answer 200 with `ok`, and on failure the `step` (`prepare`, `build`, `initialize`, `put`, `get`, `delete`)
and an `error` with the keys masked. Every full user may read the rows and the active store; everything else needs an
admin.

**System tools** (admin): list, get, find, create, update and delete for `object_store_provider`,
`system__test_object_store_provider`, `system__get_active_object_store` and `system__set_active_object_store`.

**Console**: Platform, Providers, Object Store registers and tests the stores, selects the active one and shows an admin
the problems below it.

**Refusals.** A tool gives the same refusal as an error type and starts its message with the field.

| When | Status | Code | Tool type |
|------|--------|------|-----------|
| the reserved row is given another kind | 422 | `object_store_default_must_be_db` | `validation-error` |
| an S3 row has one key and not the other | 422 | `object_store_s3_keys_incomplete` | `validation-error` |
| a folder cannot be prepared or used | 422 | `object_store_root_unusable` | `validation-error` |
| a write names the local store's id for a new folder | 422 | `object_store_local_is_reserved` | `validation-error` |
| masked keys are sent back with another `endpoint_url` | 422 | | `validation-error` |
| the edit would move a store that holds files | 409 | `object_store_provider_holds_artifacts` | `conflict` |
| the reserved row is deleted | 403 | `reserved_id_protected` | `forbidden` |
| the active store is deleted | 409 | `cascade_blocked` | `conflict` |
| a store that holds files is deleted | 409 | `object_store_provider_holds_artifacts` | `conflict` |
| the selected store does not exist | 422 | `unknown_provider_id` | `validation-error` |
| the selected store fails its test | 422 | `object_store_unusable` | `validation-error` |
| the store was deleted during its test | 409 | `object_store_deleted` | `conflict` |
| somebody else selected another store meanwhile | 409 | `active_object_store_changed` | `conflict` |

## 9. Internal contracts

**For every caller**
- Call `ObjectStoreRegistry.get_default()` and nothing else. No caller holds a backend.
- `ObjectStoreRegistry.get_provider` takes a lease and `release_provider` returns it, also after a failure or a
  cancel. A store that was dropped from the cache is closed when its last lease comes back, so an edit never breaks a
  read or write that is running.
- `primer.object_store` must not import `primer.api`, not even inside a function: the system toolset imports the checks and
  `primer.api` imports the system toolset.

**For a backend**
- `needs_location_record` is true unless the files are in the `Artifact` table.
- `serves(row)` says whether an open store still points at the row's location. S3 compares bucket, prefix, endpoint and
  region; new keys or another addressing style reach the same objects.

**Moving a store that holds files** (`check_object_store_provider_update`). A change of kind, `root`, `bucket` or `prefix`
is refused. A change of `endpoint_url` or `region` is allowed only when the new settings can see one of the files,
tested with one metadata read.

**Shared folder**
- A usable root is absolute, exists, holds the marker and takes a write. The marker is what tells the shared volume from
  an empty mount point, so it is checked on every put, not only when the store is opened.
- Only a new root is prepared (folder created, marker written), and always as the last check before the row is stored. A
  folder that holds other files is refused. A root that a stored row already names is only checked: otherwise a pod
  without the volume would mark its own empty folder.
- Each file is written aside, synced and renamed, the bytes first and the `.json` last, so a `.json` never stands
  without its bytes. A file that is missing, damaged or has the wrong length is answered as not there.
- An id is checked before it becomes a path, the folders below the root must be real folders inside it, and links are
  never followed. The root itself may be a link.
- All file work runs in a thread. A cancelled put cannot stop its thread, so it removes the files once the thread is
  done.

**S3**
- `aiobotocore` is imported only when a store is opened, so an install without the extra can import every module.
- Address and region come only from the row, never from the environment. Credentials come from the row when it has both
  keys, and from the environment when it has neither. One key alone is never completed from the environment.
- A get answers "not there" only when S3 says the key is missing. Any other error is raised, because an outage is not a
  missing file. Without the `s3:ListBucket` permission S3 answers a missing key with a 403; that one case counts as
  missing, with a warning. Reads, writes and deletes on the prefix are required.
- A put that did not finish may still have stored its object, so the object is removed in the background. Closing the
  store waits up to 30 s for that.
- `endpoint_url` is set by an admin and does not go through the outbound guard of the web tools.
- The library's own debug lines are kept off, because they would log request signatures and key ids.

## 10. Testing patterns

- `tests/object_store/` runs one contract against every backend (`test_backend_contract.py`), S3 against a server inside the
  test process. `_stores.py` has an in-memory store that needs records, for the tests of races.
- `tests/api/test_object_store*.py` covers routes, registry and switch, `tests/toolset/test_system_object_store_tools.py` the
  tools, `tests/e2e/test_object_store_switch_journey.py` a switch on a live server.
- The agent-facing page is the wiki's [runbook](../../wiki/runbooks/configure-object-store.md).

## 11. Historical decisions

- A record per file, not a provider name inside the id: "holds N files" is then one indexed count, and no backend needs
  a way to list its files.
- The active store is read on every put instead of cached, so all processes switch at the same moment.
- The reserved row must stay `db` because every file without a record is read from the database.
