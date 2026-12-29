# Stored files

## 1. Purpose

Files that people and agents keep with a workspace in the [object store](object-store.md), apart from the files on the
workspace's disk. They stay when the workspace's machine is stopped or replaced, they have links that open in a browser,
and they go when the workspace is deleted.

## 2. Conceptual model

- A **stored file** (`StoredFile`) says which object is at a path of a workspace. Folders are not rows: a folder is there
  while a file is in it.
- An **object** is bytes in a store under an id. Bytes never change under an id: replacing a file stores a new object
  and points the path at it, so a reader sees the old file or the new one, never a mix.
- A **holder** is who needs an object (`StoredObject.holders`). An object nobody holds for a day is removed by the sweep.
- Access is the workspace's own: who may read it reads the files, who has full access changes them.

```mermaid
flowchart LR
    Path["path in a workspace"] --> File["StoredFile"]
    File --> Object["object in a store"]
    Holder["StoredObject: holders"] --> Object
    Sweep["hourly sweep"] -->|nobody for a day| Object
```

## 3. Architecture patterns implemented

- [Storage](../architecture/storage.md): the file and the holds on its objects change in one `locking_transaction`, which works by id
  only, so the id of a file comes from its workspace and path.
- [REST conventions](../architecture/rest-api.md): routes over one service, errors as problem documents.
- [Access control](../architecture/access-control.md): `require_workspace` on every call.

## 4. Code layout

| Path | What it holds |
|------|---------------|
| `primer/model/stored_file.py` | the rows, their public form, ids and links |
| `primer/object_store/stored_files.py` | `StoredFiles`, the one way to read and change them |
| `primer/object_store/holds.py` | register, hold and release an object |
| `primer/object_store/sweep.py` | the leader-run removal of objects nobody holds |
| `primer/api/routers/stored_files.py` | the routes and the links |
| `primer/api/stored_file_response.py` | ranges, caching and what a browser may show |
| `primer/api/return_to.py` | coming back to a link after signing in |
| `primer/toolset/stored_files.py` | the tools for agents |

## 5. Data model

| Row | Id | Fields that matter |
|-----|----|--------------------|
| `StoredFile` | `sf-` and a hash of workspace and path | `folder` and `folders` (all parents) for listing, `object_id`, `size`, `sha256`, who and when |
| `StoredObject` | the object's id | `holders`, `idle_since` (null while held), `removing` |

A path is relative, has no empty, `.` or `..` part, and is at most 1024 bytes, because each row repeats
its parent folders. The database store takes files up to 64 MiB and holds one in memory while it is written or read. The other
stores have no limit here and pass the bytes on as they arrive, so the app-wide body limit does not apply to an upload by a
signed-in caller.

## 6. Lifecycle

**Write.** Ask for access and refuse a taken path before anything is read, store the bytes, register the object without a
holder, look once more whether the path is taken, then in one transaction: lock the file's row, write it, hold the new
object, release the old one, and last lock the workspace's row and ask for access again. An upload can take long, and the workspace may be gone or the access
revoked by then. Whatever fails after the object is registered, the sweep removes the bytes.

**Move** renames a file or a whole folder in one transaction, and never onto something that exists. No bytes are copied.

**Delete** removes the rows at once and the bytes a day later, so a download that has started can finish.

**Deleting the workspace** marks its row `terminating` first and deletes the files after, right before the row. A write
that is still running then finds the mark and fails. The mark is lifted when another deletion of the same workspace fails, so the
files are deleted once more after the row.

**Sweep.** Every hour the leader goes through the objects without a holder, oldest first. It marks one as `removing` with
its row locked, removes the bytes, then the row. A hold that comes after the mark is refused. A sweep that stopped halfway
is finished by the next, and an object that cannot be removed does not stop the others.

## 7. Persistence

Rows are in primer's database, bytes in the store that is active when a file is written (`ObjectStoreRegistry.get_files()`).
Switching the store moves nothing: older files are found through their location record. Message attachments have no
`StoredObject`, so the sweep never touches them.

## 8. Public surfaces

| Route | Notes |
|-------|-------|
| `GET /v1/workspaces/{id}/stored_files` | one folder, or everything below it with `recursive` |
| `GET /v1/workspaces/{id}/stored_files/usage` | how many files and bytes |
| `GET /v1/workspaces/{id}/stored_files/content?path=` | download, with byte ranges and an `ETag` |
| `PUT /v1/workspaces/{id}/stored_files/content?path=` | the raw body is the file; `overwrite=false` refuses to replace |
| `POST /v1/workspaces/{id}/stored_files/move` | `{src, dst}` |
| `DELETE /v1/workspaces/{id}/stored_files?path=` | a folder needs `recursive` |
| `GET /files/{workspace}/{path}` | the link |

**The link** is outside `/v1`. A browser without a session is sent to `/console/?return_to=<link>` before anything is read,
so the answer says nothing about what exists. After a sign-in, by password or single sign-on, it lands on the file.
Images, audio, video, PDF and plain text open in the browser. Everything else is downloaded, because HTML, SVG and XML
can run scripts as this site. Every answer has `nosniff` and a policy without scripts. All but PDF, audio and video shown in the
browser are in a `sandbox` too: a PDF viewer is a plugin, and a player fetches the file again, which from a sandbox would come
without the session. A type that is not shown goes out as `application/octet-stream`, so no page can load it as a script or a style.

A form in a PDF can post to this server as whoever has it open. `AuthMiddleware` ignores the session cookie of a changing request
that a browser says no script sent (`Sec-Fetch-Dest` is there and is not `empty`); the console posts from scripts only. Browsers
send that header over HTTPS and on the same machine only, so elsewhere a PDF is downloaded.

| When | Status |
|------|--------|
| the path is taken, or the file keeps changing | 409 |
| the path is not a plain relative path, or the file is too large for the database store | 400 |
| there is no such file, or its bytes are missing from the store | 404 |
| the byte range is outside the file | 416 |

**The `stored_files` toolset** gives agents the same service, with the rights of the person behind the run asked at every call.
`list_files`, `read_file` and `get_file_link` need read, the others full. The workspace is the run's own unless the call names one.

- `copy_from_workspace` and `copy_to_workspace` pass bytes between the disk and the store as a stream, so they never reach the model.
  A folder copy goes on when one file fails and names the first 50 failures; a machine that is away ends it. Symbolic links and
  primer's own trees are left out. Known gap: on a local disk, a subfolder primer may not open is left out without being named.
- `read_file` answers text by lines, 40 KiB as JSON at most, so the whole answer stays below the size at which
  a tool's output is cut. It refuses what is not UTF-8.
- A file that lands on the disk wakes the sessions that watch it, as any other write does.
- A Stop cancels a copy, since each file arrives whole or not at all, but not a delete, which runs in several transactions.

An agent works on the disk and stores what a person should keep or open: only stored files have links and outlive the machine.

**The console page** is `/platform/files/<workspace>/<folder>` (`web/src/features/platform/files/`), so a folder can be linked to.
Uploads live in a store outside the page (`uploads.ts`) and go on while the person looks at another one; a finished one leaves
the list. A name that is taken is never written over without asking: the list the page has read says so first, and the 409
of a PUT without `overwrite` says it for the rest. Closing the browser tab ends the uploads.

## 9. Internal contracts

- Nothing but `StoredFiles` writes `StoredFile` rows. `delete_workspace_files` asks nobody and is for the deletion of the workspace only.
- `hold` and `release` run inside the caller's transaction, in ascending object id. A new kind of holder needs its own
  prefix; a stored file's holder is `file:<workspace id>`, which a move does not change.
- An object gets a `StoredObject` row right after its bytes are stored. One without a row is never swept, so a process that is killed
  between the two leaves its bytes in the store.
- Two first writes of `a` and `a/b` at the same instant can both succeed, and so can a move to `a`. Both files can still be opened, moved and deleted.

## 10. Testing patterns

- `tests/object_store/test_holds.py`, `test_stored_files.py` and `test_sweep.py` run on a real SQLite database, races included.
- `tests/api/test_stored_files_routes.py` covers the routes and the links through the real sign-in, body limit and gzip layers;
  `tests/ui_e2e/test_console_stored_file_links_journey.py` plays a recording from its link in a browser.
- `tests/toolset/test_stored_files_toolset.py` runs the tools on a real local workspace, `tests/workspace/test_file_streams.py` the streams to and
  from a disk, and `tests/e2e/test_stored_files_journey.py` all of it on a live server.
- `tests/ui_e2e/test_console_stored_files_page_journey.py` uploads, replaces, moves and deletes on the page, and scrolls a folder of 450 files.

## 11. Historical decisions

- The toolset is called `stored_files`, not `files`: an install may have a tool server named `files`, which a built-in id would hide.
- Holders are rows of their own, not counted from the files, so other things than files can hold an object.
- The bytes go a day after their last holder, not at once: a reader never loses a file it is reading.
