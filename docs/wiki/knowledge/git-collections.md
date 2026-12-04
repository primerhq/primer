---
title: "Git-backed collections"
summary: "A collection whose documents come from a git repository: create it from a url, sync the tree in, and push local edits back."
order: 6
tools: [system__create_collection, system__update_collection, system__sync_collection, system__push_collection]
related: [knowledge/collections, knowledge/documents]
---
## What it is
A git-backed collection mirrors a git repository: its documents are the repository's files (by default every `**/*.md`), one collection document per file under the chosen folder. The mirror keeps moving both ways depending on the source: a read-only source stays a copy of the repository (sync in, nothing out), and a writable source also lets you edit its documents and push the edits back as one commit. Plain collections have no source and behave as always; this page covers the source.

## Concepts
- The `source` block on the collection row: `kind` (only `git` today), `url` (the remote the platform fetches from: `https://`, `ssh://` or `user@host:path`, the scheme read without regard to letter case - never with a credential or a control character in it, and a local path only when the operator enables one for the install, for tests and local development), `branch` (optional; the repository's default branch otherwise), `subdir` (an optional folder inside the repository), `include` (glob patterns of the files to import, `["**/*.md"]` by default; `**` crosses `/`), `secret_id` (an optional secret used as an HTTPS token or an SSH key; without one the server's own git configuration is used), `refresh_minutes` (an optional automatic sync period of at least 5 minutes; none = manual only), `writable` (whether local edits and push-back are allowed), `push_mode` (`direct` = a commit to the branch, `pull_request` = a pull request against it; required when `writable`) and `reserved_prefixes` (a list of document path prefixes the sync never deletes or rewrites and the push never sends; empty by default).
- The `url` never carries a credential: a password or token embedded in it is refused at create and update (the message points at `secret_id`), and the engine passes a configured secret to git through a one-shot helper, not the url. The git commands it runs put the url and branch in guarded positional positions and restrict the transports a command may use, so a crafted url cannot run a command on the server or reach a helper transport.
- A `reserved_prefix` reserves its own path and every path below it: the documents under it are the platform's own, outside the repository's tree (the [platform wiki](knowledge/the-platform-wiki) reserves `reference` and `this-install`, the trees it generates). A sync that would otherwise delete a reserved document because the repository lacks it leaves it exactly as stored; a push never sends a file under it, whatever the local documents hold.
- `source.state` is written by the sync engine, never by a client: `last_commit` (the HEAD of the last successful sync), `last_synced_at`, `status` (`idle`, `syncing` or `error`), `error` (the message of the last failed sync, cleared by a successful one) and `pending_changes` (local edits not yet pushed, on a writable source).
- Syncing makes the documents equal the repository tree: it creates the missing documents, updates the changed ones and deletes the ones the repository no longer has, and the collection's `next_fire_at` (the next automatic sync) is armed by the schedule when one is set.
- A collection without a source cannot be synced or pushed: both answer a bad request. A read-only source still syncs (that is how its documents change); it cannot be pushed.
- Every document write on a read-only git collection is refused by the server (403 `git_collection_read_only` over REST, `type=forbidden` from the tools), so the console keeps its writes drawn but disabled for such a collection.
- One sync of a collection runs at a time in a process: a second one while the first runs answers a conflict ("a sync of this collection is already running"); a push takes the same lock, so a push while a sync runs (or the reverse) is a conflict too. The scheduled path is single-flight through its lease; two processes of an install can still sync the same collection at once.
- The `source` is set at creation; the kind cannot change later. What a later update may change: the `branch`, `subdir`, `include`, `secret_id` and `refresh_minutes` fields, the write settings (`writable`, `push_mode`), or dropping the schedule. Setting or changing `refresh_minutes` re-arms `next_fire_at` (now plus the period); removing the schedule or the source clears it; an update that leaves the schedule unchanged keeps the stored pointer.

## How to
1. Create the collection with a `source` in the body of `system__create_collection`: the first sync runs inline and the answer already carries the post-sync state.
2. A failing first sync still creates the collection (`status=error` with the message): fix the cause (the url, the branch, the secret) and sync again.
3. When the repository changes, sync it in with `system__sync_collection`; with `refresh_minutes` set, the worker does it every period without being asked.
4. On a writable source, edit the documents like any other collection's, then send them back with `system__push_collection`.

## Tool calls
### Create a collection from a git repository
`system__create_collection` takes the `source` block in the `entity` body; the first sync runs before the answer returns.

```json
{"tool": "system__create_collection", "arguments": {"entity": {"id": "kb-1", "description": "The team runbooks, mirrored from git", "source": {"kind": "git", "url": "https://git.example.com/team/runbooks.git", "branch": "main", "subdir": "docs", "include": ["**/*.md"], "refresh_minutes": 30, "writable": true, "push_mode": "direct"}}}}
```

Reference: [`system__create_collection`](reference/tools/system/create_collection)

### Update the source's schedule
`system__update_collection` replaces the whole row: read it first and send it back with the changed field (here the period, which re-arms `next_fire_at`).

```json
{"tool": "system__update_collection", "arguments": {"id": "kb-1", "entity": {"id": "kb-1", "description": "The team runbooks, mirrored from git", "source": {"kind": "git", "url": "https://git.example.com/team/runbooks.git", "branch": "main", "subdir": "docs", "include": ["**/*.md"], "refresh_minutes": 15, "writable": true, "push_mode": "direct"}}}}
```

Reference: [`system__update_collection`](reference/tools/system/update_collection)

### Sync a collection from its source now
`system__sync_collection` clones or fetches the configured branch and makes the documents equal the tree; the answer carries the report (commit, created/updated/deleted) and the post-sync state.

```json
{"tool": "system__sync_collection", "arguments": {"collection_id": "kb-1"}}
```

Reference: [`system__sync_collection`](reference/tools/system/sync_collection)

### Push a writable collection's local edits
`system__push_collection` commits the pending documents and lands them per the `push_mode`: a direct commit to the branch, or a pull request against it. The `message` is the commit message (one is generated when omitted).

```json
{"tool": "system__push_collection", "arguments": {"collection_id": "kb-1", "message": "docs: add the on-call runbook"}}
```

Reference: [`system__push_collection`](reference/tools/system/push_collection)

## Gotchas
- The first sync fails with the repository unreachable (bad url, no permission, missing secret): the collection is still created, with `status=error` and the message in `source.state`. The row is a normal collection until the next successful sync; retry with `system__sync_collection`.
- A sync already running answers a conflict, from the tool and from `POST /v1/collections/{id}/sync` alike (409); so does a push of the same collection while a sync runs (or the reverse). Wait for the running one and retry.
- Pushing a read-only collection is refused (`type=forbidden`, 403 `git_collection_read_only` over REST): the source was created without `writable`. Only the `kind` is fixed after creation; the write settings (`writable`, `push_mode`) are edited with a source update.
- A push that is not a fast-forward answers a conflict: the branch moved since the collection last synced. Sync first (it takes the branch into the collection), then push again. A push never forces.
- An update that omits `source` entirely drops the source and its schedule; an update that keeps the same `refresh_minutes` keeps the stored `next_fire_at` (it is not re-armed).
- Document writes on a read-only git collection are refused (403 / `type=forbidden`) on every document door, the same way a read-level share is refused.
- The secret named by `secret_id` is never echoed: responses and error messages carry the sync state without it, and a failed sync's message is redacted.

## Related
[Collections](knowledge/collections), [Write documents](knowledge/documents).
