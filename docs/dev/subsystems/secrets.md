# Secrets

## 1. Purpose

Named secrets the platform substitutes into a run on the caller's behalf.
A secret's value is accepted in plaintext on a write, sealed with the app's
`SecretBox` before anything is stored, and served as the mask `***` and a
fingerprint by every read of every surface. Agents and operators use the
value through a `${secret:NAME}` placeholder in prompts, graph inputs, tool
arguments and other resolved fields; the substituted value never appears in
an answer, a tool output or an error message.

The design rationale and decision trail live in the (local, not committed)
design 2026-12-03 (section 2.1 the value model, 2.2 the placeholder, 2.3 the
provider, 2.4 the leak redaction), the same reference the module docstrings
carry.

## 2. Conceptual model

A secret is a name and a sealed value. The name is the identity a
`${secret:NAME}` placeholder names, unique across the install; the value is
write-only, so the only things a read can show are the mask and the
fingerprint, the first 8 hex characters of the value's SHA-256.

The run never sees the stored row. It sees a placeholder in a field; the
platform resolves the name through a `SecretProvider` (the `Secret` table
first, then the process environment under the `PRIMER_SECRET_` prefix),
judges the run's person against the row's access, and substitutes the value
in memory. The `(name, value)` pairs a resolution uses are kept for the
duration of the call so that any text that would quote a value, including
an exception message raised by the thing the value was sent to, can be
scrubbed before it is reported.

## 3. Architecture patterns implemented

- **The provider pattern.** `SecretProvider` is a discriminated config
  (`primer/model/provider.py`: `SecretProviderConfig`, `SecretProviderType`)
  with a factory (`primer/secret/factory.py`) and two backends: `store`
  (the `Secret` table plus the `SecretBox`, falling through to the process
  env only when the table holds no row for the name) and `env` (the process
  env under a configurable prefix, default `PRIMER_SECRET_`).
- **The owned-entity pattern.** `Secret` inherits `Owned` and rides the
  standard access machinery: `read` means "may be resolved in a placeholder",
  `full` means "may update, share or delete". The six CRUD routes and the
  `/access` sub-resource come from the shared factories
  (`make_crud_router(owned=True)` plus the stock access router), so the
  visibility rule (admin sees all; a user sees their own, the granted and
  the public) is the one `visible_predicate` every owned kind uses.
- **One write surface, two callers.** Sealing, fingerprinting and the
  mask-on-write rules live in `prepare_secret_write` (module level in
  `primer/model/secret.py`), called by the REST pre-write hooks and by the
  system tool pre-checks alike, with the row being replaced passed as
  `existing` (`None` on a create). A rule that the two surfaces could
  phrase differently is a rule that will be different.
- **The write-time reference check.** Every write surface of every row kind
  that can carry a reference runs `check_secret_references`
  (`primer/secret/references.py`) before it stores: the REST pre-write
  hooks (through `check_secret_references_on_write`, `primer/api/deps.py`)
  and the tool doors (the system CRUD pairs' pre-checks, the trigger and
  workspaces tool doors on their own args). A credential field naming a
  secret the writer may not use is an `EntityCheckError` (kind
  `validation`, code `secret_not_usable`) naming the dotted field path and
  the name, never a value, and both surfaces answer it with the same text
  (a 422 `/errors/secret-not-usable` at REST, `type=validation-error` from
  the tools). A `None` provider (an unwired install) no-ops: a row that
  could resolve no placeholder there has nothing to check.
- **Redaction at the seams, not at the source.** The value is substituted
  and then the text it travels in is scrubbed at the two places a value can
  escape into reported text: the direct tool path
  (`primer/agent/tool_manager.py`, `_execute_inner`) and the inner dispatch
  (`primer/agent/inner_dispatch.py`, `dispatch_inner_tool`). Both wrap their
  work in a try/except that calls `redact_exception_message` with the
  resolution's `(name, value)` pairs and re-raises the original exception.
  Every resolution also registers its pairs in the process-wide registry
  (`primer/secret/registry.py`), and every redaction point (the seams'
  output and error, `redact_payload` for events, the logging filter) masks
  against the whole registry, so a value resolved at config time stays
  redacted where it surfaces later. The mask is one word in every text the
  server writes, `[REDACTED]` (`REDACTED` in `primer/common/log.py`), and it
  does not name the secret. The masks a served row shows (`***`,
  `**********`) are not it: a save sends them back to mean "unchanged".

## 4. Code layout

- `primer/model/secret.py` - the `Secret` entity (name rule, fingerprint
  validator, the JSON-mode serializer that serves the mask), `MASK`,
  `fingerprint_of`, and `prepare_secret_write`, the shared write-surface rule.
- `primer/secret/` - the subsystem: `checks.py` (the name-uniqueness check),
  `placeholders.py` (the placeholder grammar, resolution, and the redaction
  helpers), `references.py` (the write-time reference check
  `check_secret_references`, the `secret_referrer` stamp diff
  `secret_referrer_after_write`, the identity a build resolves the
  row's references as, `referrer_identity`, and `referrer_to_record`, the
  admin-row rule of 6), `registry.py` (the
  process-wide registry of resolved values),
  `usage.py` (`rows_referencing`, the shared scan of every row kind's
  `SecretStr` credential fields for the placeholder, and
  `rows_with_referrer`, the stored `secret_referrer` stamp's exact scan;
  the per-secret "rows that reference it" read and the invalidation
  caller both call them),
  `provider.py`-level pieces via `store.py` and `env.py` (the two
  `SecretProvider` backends), `factory.py` (the discriminated-config
  factory), `invalidation.py` (`invalidate_secret_builds` and
  `invalidate_referrer_builds`, the spec 5.7 drop: scan the referencing or
  referrer rows and evict their cached builds through each registry, which
  `registries_of` reads from `app.state`),
  `__init__.py` (exports).
- `primer/common/secret_box.py` - `SecretBox`: the Fernet box the app owns
  (`SecretBox.from_key_material`, which also takes earlier keys to open
  with), `encrypt`, `rotate`, and `is_sealed`, the marker that a value is
  already ciphertext.
- `primer/secret/encryption_key.py` - where the key comes from, and the key
  file primer makes (see 7).
- `primer/secret/at_rest.py` - `open_storage`, what a start does about stored
  secrets (see 7).
- `primer/api/routers/secrets.py` - `make_secret_router` (the six CRUD
  routes with the pre-write hooks, the post-write invalidation hooks
  (spec 5.7: the pre hooks capture the name(s), the post hooks drop the
  cached builds once the write landed), and the curated tool
  declarations),
  `make_secret_access_router` (the stock access sub-resource, with the
  spec 5.7 `on_change` drop of the referencing builds) and
  `make_secret_references_router` (the per-secret "rows that reference it"
  read, a console-only skip in the route-tool inventory), mounted in
  `primer/api/_app_routes.py` with both sub-resource routers before the
  CRUD router.
- `primer/api/_app_lifespan.py` and `primer/api/app.py` - the app's
  `state.secret_box`, built by `open_storage` at startup and passed to the
  system toolset and the store provider.
- `primer/toolset/system.py` - the four curated secret tools (see 8), with
  their pre-checks wired through `pre_checks_by_label["secret"]` and the
  secret row in `crud_specs` (appended last so the `get`/`find` generated
  for the route surface are popped out of the toolset output); the
  `update`/`delete` cascades of that row capture the secret's name(s) in
  the pre-write checks and drop the referencing builds on the way through
  `primer/secret/invalidation.py` (spec 5.7, the tool surface's twin of the
  router's).
- `ui/components/secrets.jsx` - the console form (the Platform page's
  `window.SEC_SecretModal`): a password field that is never pre-filled, the
  mask-aware update, and the share dialog over the access sub-resource.

## 5. Data model

`Secret` (owned, describeable; `primer/model/secret.py`):

- `id` - `secret-<hex>`, optional on create.
- `name` - unique across the install; `[A-Za-z_][A-Za-z0-9_]{0,63}`. The
  placeholder's identity.
- `value` - a `SecretStr`; plaintext in, sealed out. The JSON-mode
  field serializer serves `MASK` on every dump (REST reads, tool outputs);
  the python-mode dump keeps the `SecretStr` so `dump_for_storage` stores
  the ciphertext. The serializer deliberately has no return annotation: a
  `str` return makes pydantic warn `PydanticSerializationUnexpectedValue`
  on every python-mode dump.
- `fingerprint` - the first 8 hex of the value's SHA-256, stamped when a
  write seals the value; validated `[0-9a-f]{8}` when present.
- `last_used_at` - moved by the store provider on each successful
  resolution.
- `created_at` / `updated_at`, and the owned `access` block.

`SecretProviderConfig` (`primer/model/provider.py`): the discriminated
config, `provider` in `{store, env}` with the env prefix. `store` is the
default: a config without a `secrets:` block reads the `Secret` table
first, so the Secrets page and `system__create_secret` work with no
configuration, and env vars still resolve through the store's
`PRIMER_SECRET_` fallback.

Every row kind that can carry a reference carries a `secret_referrer`
field (a user id): the person the row's references resolve as, stamped by
the write that adds or changes the reference (see 6). The kinds are the
ones `_ROW_KINDS` (`primer/secret/usage.py`) names: the LLM, embedding,
cross-encoder, semantic search, speech-to-text, text-to-speech, web search,
web fetch, object store, workspace and channel providers, toolsets,
channels, workspace templates, OIDC providers and triggers.

## 6. Lifecycle

A write (REST or tool) validates the entity, then runs the shared rule: a
body carrying the mask a read served keeps the stored value and
fingerprint (a create carrying the mask is refused, since there is nothing
stored to restore); a sealed value is refused (the platform seals, so the
fingerprint always comes from a plaintext the platform held); a plaintext
is sealed and re-fingerprinted. A name another row holds is a conflict
(`check_secret_name` fetches two rows so the row being replaced cannot hide
another holder behind itself).

A resolution looks the name up through the active provider. The store
backend opens the row's sealed value with the box and returns it only when
the run's person holds at least `read` (or, with no person, the row is
public); a row the person may not use answers `None` and does not fall
through to the env, so an operator variable of the same name cannot paper
over a store refusal. Only a name with no row at all resolves from the
env. A name that resolves nowhere is a `SecretNotAvailableError` raised
before any substitution happens.

A credential field of any row kind that can carry a reference may hold a
`${secret:NAME}` placeholder as its stored value (a whole-value reference;
a literal or a mixed value is not a reference). A write may add or change
a reference only when the writer may use the secret (the write-time check
above), and the row's `secret_referrer` records that writer: a new or
changed reference records the writing user, an unchanged reference keeps
the recorded person, and a reference-less write records nobody
(`secret_referrer_after_write` diffs the incoming reference map against
the stored one). That stamp runs on every write surface, the REST pre-write
hooks and the tool doors, exactly where the write-time check runs, so a
reference saved through a tool is stamped as its writer the same way.
A semantic search or speech provider is written by admins alone, so saving
one also records the saver when the recorded person is missing, deleted,
disabled or may no longer use the secrets (`referrer_to_record`), and an
admin who switches search on does the same for every provider the search
names, before anything is written; an admin who may not use a secret is
refused (`secret_not_usable`). Other kinds keep the recorded person, since
recording an editor would lend a user's row the editor's access.
A build resolves the row's references as that recorded
person (`referrer_identity`): the live user row is loaded fresh so the
current role counts (an admin's rights hold, a user's `read` is checked as
of now), and a referrer who is deleted or disabled fails the build closed
with a `ConfigError` naming the secret, never the value. A row with no
recorded referrer (a pre-stamp row) or one that references nothing keeps
today's behaviour: a grantable row or a toolset resolves as nobody, and a
workspace template keeps resolving as its owner or the person creating the
workspace. The read shape complements the
mask: a field whose whole value is exactly one reference is served as that
text, unmasked (the reference is the identity, not the value); a literal
or a mixed field keeps the mask, and an update that sends the served
reference back keeps the reference, exactly like a mask keeps a stored
literal.

A Python toolset is the exception. Its `env` may name a secret too, also in the
middle of a value, but a save checks and records nothing. The config keeps its
references (`PythonConfig.secrets_read_at_use`), and each call reads them as the
person the tool runs for, so sharing a toolset shares no secret of its writer.
See [python-runner-toolset](python-runner-toolset.md).

A delete removes the row; runs that still name it get the refusal until the
row is recreated.

A secret change drops the cached builds that reference it (spec 5.7), so the
next build resolves again instead of sending a value the write just moved:
on an update (a rename names the old and the new), a delete, and an access
change, every cached build of every row whose credential field carries the
secret's name is evicted, through each registry's own invalidation (the
bus-publishing one when the lifespan bound the bus, so the drop reaches
every process). The REST router captures the name(s) in its pre-write hooks
and drops the builds in its post-write hooks; the access sub-resource's
`on_change` hook drops them once the sharing landed; the system tools run
the same capture-and-drop around their writes (a delete captures before the
row goes, since the post-write hook cannot read a name that is gone). A
referrer user who is disabled, demoted or deleted drops the builds that
recorded them as `secret_referrer` (spec 5.3's fail-closed must not wait for
a cache to expire); the admin user routes run that drop on a role or
`disabled` change and on a delete. The scan is the shared
`primer/secret/invalidation.py` (`invalidate_secret_builds` over
`rows_referencing`, `invalidate_referrer_builds` over `rows_with_referrer`),
whose callers pass the registries by their `app.state` names (`registries_of`),
and a kind whose builds are not cached (a template, an OIDC provider, a
trigger) has nothing to drop.

## 7. Persistence

The row's `value` column holds only ciphertext: the `SecretBox` output,
sealed again like every secret field of every row (see
[storage](../architecture/storage.md#secrets-in-a-row)). The fingerprint is a
non-secret digest and is stored as it is. The module has no key of its own:
the key, and the `SecretBox` built on it, come from the start below.

### The key

`find_key` (`primer/secret/encryption_key.py`) takes the first of
`PRIMER_ENCRYPTION_KEY`, the file `PRIMER_ENCRYPTION_KEY_FILE` names (missing,
unreadable or empty is a `ConfigError`), and primer's own key file:
`encryption.key` beside the SQLite database, or `<home_dir>/keys/encryption.key`
with Postgres. With none of them, a SQLite install makes its own key file at
the start (64 random hex characters, mode 0600, never overwritten, the path said
in the log) and any other install runs without encryption and says how to turn
it on. An in-memory database gets no file. The key files are closed to workspace
commands like the database, wherever their names lead when the command starts. An
empty `PRIMER_ENCRYPTION_KEY`, `_FILE` or `_OLD` variable counts as unset.

A key has at least 16 characters. A new install also refuses a key or a session
secret set by hand that is shorter than 32; an install that already runs warns.

### The recorded state

`system_state.encryption` holds a `KeyState`: the id of the key the rows are
sealed with (16 hex characters derived from it, never the key) and `pending`,
what is not rewritten yet: `plain` for rows written without a key, else the id
of an earlier key.

### The start

`open_storage` (`primer/secret/at_rest.py`) is the start of `primer api`,
`worker` and `init`:

1. Under `migration_lock`: find the key, set the provider's `sealer`, record the
   state. A database that names a key the start does not have is a
   `ConfigError` naming the key id and the places looked at, and nothing is
   written.
2. `prepare_storage`, then the session secret, then the box.
3. Under `migration_lock`: seal every secret still plain or under another key,
   the session secret included, and set `pending` to what could not be. The first
   sealing also rewrites the stored change events of the models that hold a secret
   and removes replaced values from disk (`drop_old_copies`); if that fails the
   start goes on with a warning and the next one tries again. It never keeps an
   old key needed.

The state is recorded before any row is written, so a start killed anywhere is
finished by the next one. A row that does not read is logged by model and id and
left.

### Changing the key

Stop every primer process, then start with the new key, and the old one in
`PRIMER_ENCRYPTION_KEY_OLD`; the log says when the old one can go. When the new
key comes from a variable or a named file and primer's own key file holds another
one, that file is the old key by itself (`PRIMER_ENCRYPTION_KEY_OLD` wins when
set). The log then says the file is not needed any more; primer never deletes it.
A second change is refused until the first has finished.

Nothing stops a process that still runs with the old key, or with none when the
first key is set. It cannot read what is sealed with the new key, and what it
writes is sealed again only by the next start that has both keys.

A key change does not rewrite the SQLite file, so values sealed under the old key
can remain in its free pages: after a leaked key, change the secrets themselves
too.

### The commands

`primer encryption` (`primer/cli_encryption.py`, `--config` as for `primer api`)
takes `migration_lock` and says first what it found: encrypted or not, and where
a key comes from with its id, never the key.

- `on` makes the key file and writes no row: the next start encrypts. With a key
  already set it only says so. With `--print` it prints a new key for
  `PRIMER_ENCRYPTION_KEY` to standard output and writes no key. It refuses a
  database that is encrypted with a key it does not find.
- `forget` is for a lost key; stop every primer process first. It lists every
  stored secret that no key opens and asks (`--yes` answers; with no terminal and
  no `--yes` nothing changes). Then it removes named secrets and tool sign-ins,
  and empties the others: `""`, `https://re-enter.invalid/` where the field is a
  URL, or `${secret:ENTER_AGAIN_<random>}`, in an older primer too a reference to
  a secret that is not there, for a channel token (its rule refuses `""`) and a
  webhook's `hmac_secret` (its requests are refused until it is entered again).
  No secret can be given a name that starts with `ENTER_AGAIN_`. A session
  secret that does not open is dropped, so everyone signs in again unless one is
  configured. Rows first and the key state last, so a run killed halfway can be
  run again. A row that does not read with the secret emptied is named and left,
  and the command ends with a non-zero code.
- `off` is for going back to an older primer; stop every primer process first.
  It refuses while a row does not open (run `forget`), asks like `forget`, then
  writes the session secret and every row opened, and clears the key state last.
  After a run killed halfway this version still opens the database, and its next
  start encrypts all of it again and removes the plain copies. Named secrets
  and sign-in tokens are sealed again the way an older primer reads them: with
  `PRIMER_ENCRYPTION_KEY` when it is set, else with the session secret, so start
  it with the same two. This version encrypts them again at its next start: with
  SQLite always, with Postgres if it finds a key.

### The box and the status

`app.state.secret_box` seals with the key and also opens what the old key or the
session secret sealed; without a key it is built on the session secret.
`app.state.stored_secrets` (`EncryptionStatus`: `encrypted`, `source`, `path`,
`old_key_can_go`) is what an admin is told, and never holds the key:
`GET /v1/setup/protection` serves it to the console's Protection card and to the
notice above the System and Platform pages.

## 8. Public surfaces

- **REST** (`/v1/secrets`): the six CRUD routes (`POST`, `GET` list, `GET`
  by id, `PUT`, `DELETE`, `POST /find`) plus `PUT /v1/secrets/{id}/access`
  and `GET /v1/secrets/{id}/references`, the rows - across every row kind
  that can carry a reference - whose credential field names the secret,
  scoped to the rows the caller may see (an invisible secret answers a 404
  like a missing one). The references read is a console-only route (no
  agent surface); it serves the list the Secrets page draws. A create/update
  body takes the `value` in plaintext; every response serves
  `"***"` and the fingerprint. Name conflict is a 409 at `name`; a mask on
  create, a sealed value, a bad name or a bad fingerprint is a 422
  (RFC 7807).
- **System tools**: exactly `system__list_secrets`,
  `system__create_secret`, `system__update_secret`, `system__delete_secret`.
  No tool returns a value: the tool payloads dump the model in JSON mode,
  which is where the mask serializer serves. A generated route tool
  (`secrets__get`, `secrets__find`, and the two access tools) still exists
  on the route surface but is not offered in the system toolset.
- **The console**: the Platform > Secrets page (the page config in
  `ui/components/console/nv-platform.jsx`, the form in
  `ui/components/secrets.jsx`). The value is a password field that is never
  pre-filled; an update with nothing re-entered posts the served mask back
  and keeps the stored value; sharing is the shared share dialog over the
  access sub-resource. The edit form lists the rows that reference the
  secret (the references read). Every credential field in a provider,
  toolset, channel, OIDC or workspace form is the shared secret-or-value
  control (`ui/components/shared/secret-ref.jsx`): a literal value or a
  whole-value reference drawn as the chip, with the picker of the secrets
  the person may use; a save the server refuses at the field (the
  write-time reference check) is said under that field.
- **Artifact pages**: a page, and a run that a page started, has no secret
  by name, whoever is looking: its author would say where the value goes. A
  toolset with the secret in its own configuration works as for any run.
- **The placeholder**: `${secret:NAME}` in any field the resolution seam
  resolves (`resolve_row` for the row-backed fields the REST surfaces
  carry, `resolve_arguments` for tool arguments on the direct tool path and
  the inner dispatch). A credential field that stores a reference resolves
  it through the same seam at build time (as the row's `secret_referrer`),
  and the read serves the reference as itself (6).

## 9. Internal contracts

- `prepare_secret_write(entity, existing, *, box)` mutates the entity in
  place and raises `EntityCheckError` (kind `validation`, field `value`) on
  a refusal; callers translate it to their surface's error shape (422 /
  `type=validation-error`).
- `check_secret_name(entity, *, storage_provider, ignore_id=None)` raises
  `EntityCheckError` (kind `conflict`, field `name`).
- `resolve(text, *, identity, provider)` returns `(text, used)` where
  `used` is the `(name, value)` pairs, first-appearance order; the pairs
  feed `redact_result` and `redact_exception_message`, which replace every
  value with the mask. The call's own arguments keep the placeholder the
  model wrote.
- Every resolution registers its pairs in the process-wide registry
  (`primer/secret/registry.py`, `register_pairs`): the per-call
  `resolve_arguments` and the config-time `resolve_row`. `redact_result`,
  `redact_exception_message` and `mask_values` (the log filter and
  `redact_payload` mask through it) act on the union of the call's pairs
  and the whole registry; the in-flight `secret_redaction` window is a
  subset of the registry and stays for the per-call log/event masking
  semantics. `redact_exception_message` also scrubs the
  `__cause__`/`__context__` chain (bounded, cycle-safe).
- The workspace re-attach (`WorkspaceRegistry.get_workspace`) resolves the
  two env halves separately, as the create path does: the template snapshot's
  references as the template's recorded referrer (the LIVE user row of its
  `secret_referrer`; a disabled or deleted referrer fails the attach closed,
  naming the secret and the reason), and the row's own `overrides.env`
  references as the workspace row's referrer (the person
  `new_workspace_row` recorded when the overrides named a secret), each
  falling back to the workspace's owner (the row's first `access.owners`; a
  row without owners keeps the no-identity behaviour, public and env secrets
  only). A non-public secret the person no longer holds read on fails the
  attach with a `ConfigError` that names the secret, never the value (fix
  round 1, I-2; the merged-copy resolution as the template's referrer was
  review T2 finding 2).
- The store provider answers `None` for a name it may not show and moves
  `last_used_at` on each successful store resolution.

## 10. Testing patterns

- `tests/model/test_secret.py` - the entity: name rule, fingerprint
  stamping and validation, the mask serializer in JSON mode and the
  `SecretStr` passthrough in python mode, and `prepare_secret_write`'s
  four cases (plaintext, mask on an update, mask on a create, sealed).
- `tests/secret/` - `test_placeholders.py` (the grammar, resolution,
  redaction, the process-wide registry at the redaction points, and the
  exception-message scrub including the `__cause__`/`__context__ chain),
  `test_registry.py` (the registry itself), `test_checks.py` (name
  uniqueness, the two-row fetch), and the provider tests.
- `tests/secret/test_references_check.py`,
  `tests/secret/test_references_resolution.py` and
  `tests/secret/test_references_read_shape.py` - a reference in a
  credential field: the write-time check's refusals and passes (an unknown
  name, another user's private secret, the environment fall-through, the
  admin pass), the `secret_referrer` stamp and the resolution as the
  recorded person (a deleted or disabled referrer fails the build closed),
  and the read shape (a whole-value reference served as itself, a literal
  and a mixed field masked, the round trip keeps both).
- `tests/api/test_secret_reference_write_surfaces.py` - the REST
  write-time check across the row kinds on a real storage: the 422
  `secret_not_usable` names the dotted field path and the secret, never a
  value, on the create and the update doors alike.
- `tests/toolset/test_system_secret_references.py` - the tool doors: the
  same refusal as `type=validation-error` from the system CRUD tools
  (`create_toolset` and `update_toolset`), nothing stored.
- `tests/api/test_secrets_router.py` - the REST contract on a real SQLite
  storage: seal at rest, mask and fingerprint on read, the 409/422 shapes,
  the mask-aware update, visibility (owner/granted/admin), the access
  round trip, the rev-stale 409, and the 404s out of access.
- `tests/secret/test_usage.py` and `tests/api/test_secret_references_route.py`
  - the per-secret references read: the scan's whole-value, mixed and
  dict-field matches and its per-person scoping, and the route's 404s
  (unknown id, invisible secret) and its person-scoped list.
- `tests/toolset/test_system_secret_tools.py` - the tool surface: exactly
  the four tools, seal at rest, the same refusal shapes as the REST,
  metadata-only list output, visibility, and delete.
- `tests/agent/test_inner_dispatch.py` and
  `tests/agent/test_tool_manager_secrets.py` - the leak redaction at the two
  seams: a failure that would quote a resolved value is scrubbed before it
  is reported, on both the direct tool path and the inner dispatch, and a
  value resolved at config time (a workspace env, an MCP stdio env, a
  provider credential) is redacted from a later tool output and error.
- `tests/workspace/test_reattach_resolves_as_owner.py` - the re-attach
  resolves the template env secrets as the workspace's owner: a secret the
  owner still holds keeps the workspace working after a restart; a revoked
  grant fails closed, naming the secret.
- `tests/ui/test_platform_secrets_page.py` - the console wiring and the
  form itself, run in V8 on the mini_react harness: no pre-fill, the
  mask-aware update body, the local name refusal, and the share dialog.
- `tests/e2e/test_secret_reference_toolset.py` - the spec 6 E2E line on a
  live server: a toolset whose `Authorization` header names a user's
  private secret sends the resolved value to the in-repo test MCP server,
  the read serves the reference as itself, and a second user's save is
  refused 422 naming the field and the name, never the value.

## 11. Historical decisions

- The mask is served by a JSON-mode field serializer rather than by
  response shaping at each surface, so the REST reads and the tool outputs
  get it from one place; the python-mode passthrough keeps
  `dump_for_storage` honest.
- `prepare_secret_write` raises `EntityCheckError` instead of a pydantic
  `ValidationError` because both surfaces already translate
  `EntityCheckError` into their error shape, and a pre-hook that raised a
  `ValidationError` would have needed its own conversion at each surface.
- The store provider's env fall-through is one-directional by design: a
  store refusal is final for that name, so an operator cannot bypass a
  grant they set. Only an absent row falls through to the env.
- The leak redaction lives at the two seams where a resolved value can
  reach reported text (the tool manager's direct path and the inner
  dispatch) and at the redaction points (the tool output and error at both
  seams, `redact_payload` for events, the logging filter): every
  resolution registers its `(name, value)` pairs in the process-wide
  registry, and every redaction point masks against the whole registry,
  not only the in-flight window of the call that resolved the value. The
  review that found this (part 1 fix round 1, C-1) was the case where a
  workspace's template env held a secret: the value lived in the workspace
  process after the attach's window closed, so a later `printenv` carried
  it into the transcript unredacted, for a principal that held no read on
  the secret. The per-call window stays as is - it is now a subset of the
  registry.

## 12. The boundary redaction cannot hold

The platform substitutes the value and scrubs the text it comes back in,
but spec 2.4 puts the value into the workspace process on purpose (a
template env value). Anyone who can run commands in a workspace can
therefore use the secrets in its environment: the value is in the shell's
environment, and a command may copy it somewhere the platform does not
scrub (a file it writes, a request it sends). Redaction is best-effort: it
recognises the exact value, so an encoded or split value (base64, hashed,
concatenated into a larger string) is not recognised and is not redacted.
The console's workspace share dialog carries a one-line note to this
effect when the workspace's template env uses a secret; the row's
response-only `env_uses_secret` flag (served because the env values
themselves are masked) is the dialog's only signal.
