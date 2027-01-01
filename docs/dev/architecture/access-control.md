# Access Control

## 1. Purpose

Access control decides which user may read, change, share or delete an entity. Every user-created entity of an **owned** kind carries an `access` block on its row: owners, users it is shared with at a level, and whether it is public. One package, `primer/access/`, turns a caller into a person and decides levels, and every route, system tool and MCP call goes through it, so the doors cannot disagree.

The levels are `read`, `full` and `owner`. Public means `read` for every full user. Admins (and the system principal when auth is off) hold `owner` on everything; a `restricted` account holds nothing. An agent or graph never brings access of its own: the person behind the run decides.

- **Owned:** agents, graphs, toolsets, workspace templates, channels, workspaces, collections, triggers, artifacts (`PageArtifact`; whoever may use the workspace one was made in may use it as well, at most at `full`).
- **Inherited:** everything inside a workspace (sessions and transcripts, files, state log, tap, events, yields, approvals, external tool calls, terminal, graph-run logs) takes the workspace's access; a document takes its collection's and a subscription its trigger's, checked on every door.
- **Grantable:** model profiles and the providers a user's entity references carry an admin-set **use** grant.

A **Person** is a user id plus a role, derived per request from the cookie user, the bearer token's owner or the system principal. The **actor** is the innermost entity acting (the session's agent, a graph node's agent, a sub-agent, or the user over MCP); it never adds access.

A row the person holds no level on answers like a missing one (REST 404 with the missing-row text, a tool `not-found`). Too low a level is REST 403 `access_denied` / tool `forbidden`. Ids and slugs are not secrets: a create that collides with one answers a conflict.

## 2. Visual overview

```mermaid
flowchart LR
    req[REST request] --> person[Person: user_id and role]
    run[turn: turn_person else initiated_by] --> person
    mcp[MCP call] --> person
    person --> pol[policy: level_of, require, visible_predicate]
    row[(row access block)] --> pol
    pol -->|one row| verdict[allow, 404 or 403]
    pol -->|lists| store[(filtered storage query)]
    ws[(workspace access)] --> inherited[sessions, files, approvals, events, tap, terminal]
    person --> ws
```

## 3. Public surface

| Module | Provides |
|---|---|
| `primer/model/access.py` | `AccessLevel`, `Access` (`owners`, `grants`, `public`, `public_tools`, derived `members`, `rev`), the `Owned` and `Grantable` mixins |
| `primer/access/person.py` | `Person` and `person_from_request` (a token acts as its owner), `person_from_ref`, `person_for_tool` (the turn's person, else the acting person, else the MCP caller), `identity_doc` |
| `primer/access/acting.py` | `acting_as`, `acting_person`, `actor_label` (`user:<id>` or `system`); imports nothing from primer |
| `primer/access/policy.py` | `level_of`, `require` (missing raises not found, too low `AccessDeniedError`), `visible_predicate` and `readable_ids` (list filters, `None` for admins), `catalogue_predicate` |
| `primer/access/tools.py`, `infra.py` | `toolset_use`, `may_use_toolset`; `usable` for grantable rows |
| `primer/access/service.py` | `get_access_view`, `set_access`, `lookup_users`, `update_keeping_access` |
| `primer/access/workspaces.py` | `require_workspace`, `require_session`, `readable_workspace_ids`, `scope_to_readable_workspaces`, `WorkspaceAccessWatch` |
| `primer/access/lifecycle.py` | `heir_for`, `hand_over` |
| `primer/common/signing.py` | `timed_serializer`: every signed cookie, address, pass and ticket, with HMAC-SHA256. Login cookies that a release before 2.0 signed with SHA-1 are still read, and that goes in the release after it |

`set_access` is for owners, takes the whole desired state, refuses an empty owner list, unknown, disabled or restricted users and per-tool flags on kinds without tools, and writes only the `access` block with `patch_if` guarded on `access.rev`.

Routes: `make_crud_router(..., owned=True)` (or `row_guard` and `list_filter` for an inherited kind), `make_access_router` (`GET` / `PUT /v1/{plural}/{id}/access`), `GET /v1/users/lookup` (username prefix, or up to 200 `?ids=`). Tools: `system__get_entity_access`, `system__set_entity_access`, `system__lookup_users`. The console reads a workspace's access to offer read-only views; sharing is set through the API and tools.

## 4. How to add a new implementation

**A new owned kind:**

1. Mix `Owned` into the model.
2. Add the GIN index on `access->members` for its table to `_HOT_FIELD_INDEXES` (`primer/storage/postgres.py`).
3. Pass `owned=True` to `make_crud_router` and mount `make_access_router` **before** it. Every other route that reads the row calls `require(person, row.access, level, what=...)`.
4. Tools: `_crud_tools_for(..., owned=True)`, or `person_for_tool(ctx)` with `require` / `visible_predicate`, and add the kind to `_KINDS` in `_system_access.py`.
5. Add a forward-only migration ([storage](storage.md#data-migrations)) giving existing rows an owner.

**A route or tool inside a workspace** adds no access of its own: call `require_session` or `require_workspace` before anything is read, written or announced (read to view, full to act, owner to delete or share), and never admit a session's creator on that alone. A cross-workspace list ANDs the readable workspace ids into the query (`None` means no filter; an empty list answers an empty page, since `IN ()` is not SQL).

**An inherited kind** checks its parent on every door and is never wider than its parent.

## 5. Existing implementations

| Kind | Where | Notes |
|---|---|---|
| Agent, graph | `compute.py`, system and `crud` tools | A run needs read for its person, re-checked every turn |
| Toolset | `providers.py` | The only kind with `public_tools` |
| Workspace template | `workspaces.py` | Creating from it needs read; a save refuses a `document` file source in a collection the saver cannot read |
| Channel | `channels.py` | |
| Workspace | `workspaces.py`, `tap.py`, `terminal.py`, `browser.py` | No `public_tools` |
| Inside a workspace | sessions, yields, approvals, external tools, events, graph-run logs, `workspaces` toolset, trigger targets (`primer/trigger/reach.py`) | Table below |
| Collection, document | `knowledge.py`, `collections` toolset, wiki tools | Below |
| Trigger, subscription | `triggers.py`, `trigger` toolset, channel-binding tools | Below |
| Model profile, providers (LLM, embedding, cross-encoder, vector store, workspace, channel) | their routers | Use grant |
| MCP OAuth sign-in | `mcp_oauth.py` | Keyed by (toolset, user), not an owned kind ([mcp-oauth](../subsystems/mcp-oauth.md)) |
| Event log actor | storage and `events/recorder.py` | See Event attribution |

## 6. Wiring

### Owned rows

The auth middleware sets `user_id` on every `Principal` (token owner for bearer, `None` for system), and persisted refs keep it. List filters query `access.members` (GIN on Postgres, a scan on SQLite). A workspace create stamps the creator as owner (an id-less caller writes an unowned row); `access` in a create or update body is ignored. Seeded agents and the default template are public with no owner. A delete blocked by a reference names the referencing row only if the caller can read it.

### Workspaces and what inherits from them

A stranger gets the missing-row answer (a session route in the session's words), too low a level 403, admins pass. Revoking a grant also removes access to sessions the person created.

| Kind | read | full | owner |
|---|---|---|---|
| Workspace | get, list, state log, tap, events | rename, events toggle, reply binding, diagnostic exec, attach, main session | delete, sharing, `terminal_user_access` |
| Files | tree, list, read, download | write, mkdir, move, delete | |
| Sessions | get, list, turn log, messages, timeline | create, steer, restart, resume, pause, cancel, interrupt, delete, rename, compact, rewind, binding switch, response format, dismiss queued message | |
| `ask_user`, yields, approvals, external calls | pending | respond, cancel (the approver spec still applies; approval policies stay admin) | |
| Terminal | | connect, plus `terminal_user_access` for a non-admin | |
| [Live browser](../subsystems/workspaces.md#live-browser) | | watch; take control, type, go to an address and clear sign-ins need what Terminal needs | |

The `workspaces` toolset applies the same levels for the turn's person; sending messages or steering another session needs full on the target's workspace; a subscription owner needs full on its target workspace, checked on save and on every fire (`target_out_of_reach`). A run anywhere reaches only what its person can.

### The turn person

Identity is per turn. `WorkspaceSession.turn_person` is written by the wake that arms a turn, in the same `patch_if` (`_write_the_wake`, `primer/session/enqueue.py`). A turn runs as `turn_person`, else `initiated_by`, re-ranked by the current role and refused when the account is deleted or disabled. The bound agent or graph is re-read every turn (needs read), and the person must still hold full on the workspace (`refuse_run_without_workspace_access`), so a revoke stops the next turn and every resume: the transcript gets an error record, `last_turn_error.code` is `workspace_access_revoked` and the session ends failed. A revoke does not interrupt a turn already running.

| Input | The turn runs as |
|---|---|
| REST steer, restart | that caller |
| Resume | the caller only if the session never ran a turn; otherwise the parked person |
| A queued message | its sender (`attribution["by"]`) |
| `message_session`, steer and restart tools | the sending run's person |
| Trigger `session_append` | the fire's owner; a fire with no person keeps the session's |
| Channel-thread reply | the session's creator (channel senders are not users) |
| `ask_user` answer, external tool results | the sender |
| Approval decision, yield cancel, other resumes | unchanged: the parked person |

An approval lends nothing: it permits one call, not the admin's role or private resources. A full-access peer who steers another's session must never borrow the creator's private toolsets, collections or tokens.

### Events and waits

A non-admin's `GET /v1/events` must name a readable `workspace_id` and sees only user-safe kinds (`primer/events/visibility.py`). A non-admin `wait_for_event` is pinned to a workspace the person can read (else the run's own), unless an `eq` matcher names the run's own children or a session the person can read: those may live in any workspace. At delivery the dispatcher checks the waiting run's person on the event's workspace: a revoked grant consumes the event without waking it, and a storage error holds the cursor.

### The per-user default workspace

Every full user has a private default workspace (`User.default_workspace_id`), created at first sign-in (`ensure_default_for_request`, which never fails a sign-in): `ws-<user id>`, from the configured template, owned by the user. That id space is reserved (409 to clients). An existing row with the id is adopted only if it is the user's alone and private; otherwise a new `ws-<user id>-<n>` is made. The first admin adopts the install-wide default when it is unowned and private. A restricted user gets none. `resolve_default_workspace_id` answers per caller, and `is_default` on rows follows it. Nobody's default workspace can be deleted.

The role welcome (`welcome_acked_roles`, `POST /v1/auth/welcome/acknowledge` and `/reopen`) is unrelated to provisioning. Each write runs in one transaction that locks the user row first, re-reads role and disabled state, and patches only the acknowledgement, because role and disabled edits do not bump the session epoch.

### Live connections

A tap, terminal or browser connection is checked when it opens and again while it lives (`WorkspaceAccessWatch`): the tap before it sends, the terminal before it takes input, the browser every second. Losing the needed level ends it with the refusal a new connect would get. The terminal and browser WebSockets also refuse a page of another origin (4403, `primer/api/ws_origin.py`); behind a proxy that rewrites `Host` and sends no `X-Forwarded-Host`, `PRIMER_PUBLIC_URL` has to be set. Separately, every long-lived connection is re-checked every `auth.revalidate_interval_s` (5 s; 0 off) for the account and token: gone, disabled, revoked, expired or weakened ends it (WebSocket 4401). A storage error is tolerated briefly, then fails closed for open-ended connections.

Cross-workspace lists (sessions, pending yields, external calls, approval records) are filtered to readable workspaces, so totals count only those. Records whose session was gone at the 1.0 upgrade are visible to admins only.

### Collections and documents

| Level | Allows |
|---|---|
| read | get, list, tree, read, grep, search, search status |
| full | update the collection, write, move, delete and import documents |
| owner | delete, share, enable or disable search |

REST uses `_require_collection`, tools `collection_for`. Writes to a `system` collection are refused for everyone. The search block changes only through `PUT` / `DELETE .../search` (403 `collection_search_protected` otherwise; a body that echoes it passes). Special collections: `system` is public and every regeneration keeps it so; `_internal_*` have no owners (admin only); the `this-install/` live map lists only public entities, except provider pages.

### Triggers and subscriptions

| Level | Allows |
|---|---|
| read | get, list, subscriptions, parking on the trigger |
| full | update, `fire_now`, subscription writes, channel bindings |
| owner | delete, `rotate_token`, sharing |

Every function of `primer/trigger/service.py` that takes `person` enforces the level; `person=None` is a platform call, so routes and tools must pass the caller (a static test checks). A fire runs as the trigger's and subscription's owner at the lower of their current roles (`principal_for_fire`); a subscription with no owner is refused. Saving a channel trigger or binding needs read on the channel; a provider-wide one is admin only. The webhook token is masked except for its run-as owner and admins.

### Whole-row writers

A writer that changes some fields of an owned row writes only those fields, or every field but `access`, so a concurrent sharing change is never undone: owned updates use `update_keeping_access` (409 on a sharing change), and platform writers patch their fields (`write_collection_fields`, `write_trigger_fields`).

### Run identity

Every run carries the person (`ToolContext.initiated_by`) and the actor (`ToolContext.actor`); approval policies receive both as `identity` (`identity_doc`).

### The tool list

A run's tool list holds only what its person may use (`toolset_use`, one batched read): built-in toolsets are open to full users; a toolset row the person holds a level on gives all its tools, otherwise only its `public_tools`; a restricted person gets nothing. An unusable MCP toolset is never listed remotely, so it causes no connection or sign-in prompt. Every inner door asks again (`inner_access_refusal`), so an approved re-run after a revoke is refused as missing. A graph tool call with no identity is an unattributed user, never system. REST catalogues show the public tools of rows the person cannot otherwise see, without listing the row.

### Grantable infrastructure

A `Grantable` row has no owners; a `read` grant means *use*, and `public` opens it to everyone. Only admins create, edit, delete or grant (the `access` block in a body is ignored and edits keep it). A non-admin's view shows only their level and `public`, never who else holds a grant. New rows are private; bootstrap providers are public, and the seeded roster's profile and providers are published only while the roster is first written and never once an admin has shared them.

`usable(sp, person, model, id)` answers `None` for missing or unusable alike. The saver is checked when a reference is written (only what an edit adds) and the running person when it is used:

- **Profiles:** the run needs use of the profile and of every provider it resolves to; a grant on an aggregate covers its members, not the reverse. A refusal (`model_profile_unusable`) fails the turn and pauses the session, so a grant then `/resume` runs it.
- **Workspace and channel providers:** needed at workspace create, template save, channel save and binding.
- **Search providers:** enabling and every search need the embedder, vector store and cross-encoder; `auto` falls back to full text. Indexing refuses to embed through a provider no owner of the collection may use, failing closed.

### Global settings

Web search and fetch, speech, object store and MCP exposure settings are readable by full users and writable by admins only (probes too). A non-admin read masks keys completely and drops URL userinfo (`serve_global_settings`). The MCP catalogue of exposable tools stays admin.

### The acting person

The auth middleware records who every request acts for (`acting.py`); the tool manager runs each listing and call of a run under its own person, so a task spawned from another request is not attributed to it. `person_for_tool` without a context and the event writers read it. Worker internals and dispatchers act for nobody.

A browser MCP sign-in belongs to one person, and a call sends only that person's token; nobody to act for means no browser token. Client credentials are one shared row per toolset.

`/v1/mcp` exposes only reserved built-in toolsets, whatever the allowlist says (`is_exposable`), so no owned toolset or personal sign-in is reachable there, and tools run as the MCP caller.

### Event attribution

Every CRUD and action event records `actor_label(acting_person())` (`user:<id>`, else `system`); an explicit `actor=` wins. The acting agent is not part of the label.

### Lifecycle: deleting, demoting, disabling

`DELETE /v1/admin/users/{id}` (admin only, idempotent) refuses to remove the last admin, disables the account first, hands over sharing, forgets MCP sign-ins and deletes the row; a half-done run is finished by repeating it. `hand_over` gives the heir (the deleting admin, else the oldest enabled admin, else nobody) rows the user solely owned, drops the user's grants, and keeps co-owners and others' grants, one rev-guarded patch per row. Grantable rows lose only the grant. The user's triggers are **disabled**, not transferred, so they never run with the heir's access; a full-access editor takes them over and re-enables. The default workspace is handed over and renamed `<username> (deleted user)`. API tokens, SSO links, session identities and the event log are left alone.

Demotion and disable remove nothing: `level_of` gives a restricted or disabled person nothing, and a promotion restores it. `set_access` validates only the users an update adds.

## 7. Testing patterns

`tests/access/` pins policy, derivations and that list visibility equals `level_of` for every row and person. REST access tests use a test-only `X-Test-User` header on real SQLite (`tests/api/test_crud_owned.py`). Live two-user journeys are `tests/e2e/test_access_*` (CI only); the GIN index is checked in the Postgres lane.

## 8. Historical decisions

- **Access lives on the row**, so one write changes it, the CRUD event carries it and a list filter is one indexed predicate.
- **`public_tools` does not make a toolset listable**: single public tools are reached through the tool catalogue.
- **Levels replaced the session and trigger rank rules**: rank decides role floors and fires, a level says who was given what.
- **A turn runs as whoever started it**, not the session's creator, so access is decided per turn.
- **Inheritance is by check**, so a child can never be wider than its parent.
