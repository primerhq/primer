# Services

## 1. Purpose

Web apps published through the REST API, versioned as immutable snapshots,
and served at `/svc/{name}/` by any API replica. A service's dynamic behaviour is
stateless by construction: bundle python functions execute per-request
in the python-runner sandbox, so serving scales with API replicas and no
workspace is ever in the serving path. Workspaces are where agents
author bundles; publishing detaches the app from them entirely.

Design rationale and the full decision trail live in the (local, not
committed) spec `docs/superpowers/specs/2026-08-08-services-design.md`.
Phases 1-2 serve assets and bundle functions. The workspace publishing tool
also implements the agent-facing directory workflow. Phase 3 (tool dispatch
through a manifest allowlist and an anonymous service principal) remains planned.
`viewer_auth="none"` already applies to static files and
published functions; it does not make an unbuilt tool gateway available.

## 2. Conceptual model

A service is a name and a pointer. The name is the public URL; the
pointer is the version currently active. Publishing appends an immutable
version and moves the pointer, so rollback is the same operation aimed
backwards, and nothing that has ever been served can change underneath a
viewer.

Serving is stateless by construction. A request resolves a name to a
version, streams content-addressed blobs, and (for a function call) runs
one python file in a fresh sandboxed process. No workspace is in the
path, which is why serving scales with API replicas rather than with the
authoring plane.

## 3. Architecture patterns implemented

- **Immutable versions with a movable pointer.** Publishing never mutates
  a served version; activation is a pointer swap and rollback is the same
  swap in reverse.
- **Exposure lives on the row, not in the bundle.** A publish must never
  silently flip a service public, so `viewer_auth` is service state that
  an operator sets, not manifest content an agent writes.
- **Immutable files all the way down.** Every bundle file is an
  artifact whose bytes never change under its id (a publish writes new
  artifacts; it never rewrites one), so `ETag` is the artifact id and
  `Cache-Control: immutable` is honest rather than optimistic.
- **The serving plane can be split off.** `PRIMER_SERVE_ONLY=1` mounts
  `/svc` plus observability and runs no worker, so service traffic can be
  kept off the control plane entirely.

## 4. Code layout

`primer/model/service.py` holds the entities; `primer/service/bundle.py`
validates an uploaded bundle as pure bytes-in with no I/O;
`primer/service/publish.py` persists a version; `primer/service/serve.py`
resolves names; `primer/service/gateway.py` executes functions;
`primer/api/routers/svc_serve.py` is the unprefixed serving router. The
console surface is `ui/components/services.jsx`.

## 5. Data model

### Entities (`primer/model/service.py`)

- `Service` (Describeable): `name` (URL slug, `[a-z0-9][a-z0-9-]{1,62}`,
  `_client` reserved), `active_version_id` (None = unpublished),
  `viewer_auth` (`console` | `none`), `harness_id`. The exposure setting
  lives on the row, NOT in the manifest: a publish must never silently
  flip a service public. Renaming a published service is a 409 because
  the name is the public URL.
- `ServiceVersion` (Identifiable): `service_id`, monotonic `version`,
  the parsed `ServiceManifest`, `files` (bundle path -> `Artifact` id),
  and `ServiceFunctionSpec[]` derived at publish so serving never
  re-parses source. Immutable once created.
- `ServiceManifest` (`service.yaml`, `extra="forbid"`): `entry`
  (default `index.html`), `functions` (python files; auto-populated
  with `functions.py` when present), `tools` (reserved phase-3 grants;
  validated to existing toolsets and stored at publish, but not callable
  because `Primer.tool` and tool dispatch are not implemented).

## 6. Lifecycle

### Publish pipeline

`POST /v1/services/{id}/versions` (gzipped tar body) ->
`primer/service/bundle.py::validate_bundle` (pure bytes-in, no I/O):

- caps: 10 MiB uncompressed, 200 files, regular files only, no
  absolute/escaping paths;
- manifest parse with unknown-key rejection;
- every functions file runs through the python-runner registration
  (`register_module(..., require_docstrings=False, allow_yielding=False)`):
  annotations are still mandatory (they build the schema), the
  docstring anatomy is not (these descriptions never reach LLM
  context), and any `@resumes` companion fails the publish because the
  gateway is synchronous.

`primer/service/publish.py` then persists: one artifact per file, put
through the routing store into the ACTIVE artifact store
([artifact-storage](artifact-storage.md)), the version row, the active
pointer (unless `?activate=false`), and retention pruning (newest 20
kept, the active version always kept).
`POST /v1/services/{id}/_activate` repoints (rollback = pointing back).
Deleting a service cascades versions and artifacts.

The generated admin tool `services__publish_service_version` calls this same
pipeline. It takes `service_id`, a required `body` containing the base64-encoded
gzipped tar bundle, and optional `activate` (default true). The route declares
a binary `application/octet-stream` body in OpenAPI so generated dispatch
decodes the base64 into the original archive bytes. REST continues to consume
raw bytes (including existing `application/gzip` callers); its validation and
authentication order are unchanged. This tool publishes a prepared archive,
not a workspace directory. It uses the normal generated-write approval gate.

### Publishing from a workspace session

An administrator in a workspace session can call `system__publish_service`
with `{"name": "status-app", "path": "apps/status", "bundle_digest": "..."}`.
The handler resolves the
initiating person, verifies read access to the workspace supplied by the turn,
and requires service-management authority. Its shipped gate (admin approval
only) seeds disabled: the fresh-install seed writes it off, and on existing
installs migration 35 creates it and migration 36 switches it off.

The approval is bound to the content, not just the name and path
(review 2026-11-23, 5.8). The approval gate parks the call before the handler
runs, and the card shows only the call's allowlisted arguments, so the
content identity must be an argument: the agent first calls
`system__inspect_service_bundle` on the path (read-only, admin-only), which
captures and validates the directory and returns the `bundle_digest` and the
file list. The card shows `name`, `path` and `bundle_digest`. At promotion
the handler re-captures, validates, and computes the canonical digest of the
validated file map (path to SHA-256 of the content, sorted by path); a
capture that no longer matches the approved digest is refused with
`conflict` before any service or artifact write. The digest is over the file
map, not the capture bytes: a capture's member order is not canonical, so two
unchanged captures of the same directory hash alike while any content or
file-set change hashes different. Publishing runs the bundle's code on the
API host (the hardened python runner, not the workspace's container) and
serves its JS first-party on the console origin; the operator approving the
card is approving that. The REST upload
(`services__publish_service_version`) is not digest-bound: an operator POSTing
the bytes directly is itself the approval.

Startup refuses
to serve or start runtime owners if its early critical publisher-only seed or
verification fails, including a fresh install already stamped schema35. Storage
is closed before refusal. Publisher lookup reads semantic policy rows under both `system` and `_system`,
paging past disabled rows before selecting enabled policies with the live model's
boolean decoding (including an omitted field's true default and readable stored
string booleans). Explicit disabled choices and custom settings remain intact.
Malformed matching rows refuse lookup rather than disappear behind a raw SQL
boolean filter. Duplicate enabled policies retain the existing most-restrictive,
stable-ID selection. Pages are separate reads, not a transaction-wide snapshot;
post-start edits retain the resolver's invalidation and cache-TTL contract. Operator
policy customizations are retained; migration16 is unchanged. The workspace ID and viewer authentication are outside the tool schema.
An external MCP caller can use the generated archive tool.

Capture starts at a dedicated relative directory. Member paths start inside that
directory. The local backend opens components relative to directory descriptors
without following links. Container and Kubernetes backends run the same bounded
operation inside workspace runtime protocol 1.7. Older runtimes refuse this
operation. The producer bounds traversal to 1,000 members, 200 files and 10 MiB
of regular file content, and rejects special files, linked files, Git metadata
and overlap with reserved workspace directories. Finish writing the directory
before calling. Capture reads individual files without a tree-wide snapshot.

Capture has a 30-second deadline before publication writes. On the runtime
client this includes waiting for the connection and its response. Each local
platform process or standalone workspace runtime accepts one capture at a time.
A timeout or disconnect abandons the result. The filesystem thread retains its
slot until it exits, even if a filesystem read outlasts the caller. A concurrent
attempt returns a conflict. Traversal checks for abandonment between entries.
The deadline applies to capture and leaves the existing publication write
and approval behavior intact.

The tool uses the same bundle validator, manifest grant lookup, artifact store
and version publisher as the REST upload. A new name gets console authentication.
Republishing preserves the service's exposure. Harness-managed names must be
published through their harness. Success returns `service_id`, `version_id`,
`version` and the relative `url`. Serving replicas can cache the previous lookup
for five seconds. Validation precedes auto-creation. A later storage failure
can leave an unpublished service or a stored version awaiting activation;
inspect versions before retrying, since publishing again creates a new version.

## 7. Persistence

Versions, their manifests and their function specs are storage rows;
bundle files are artifacts in the store that was active when the
version was published (an `Artifact` row for the database store, files
or objects with a location record for a filesystem or S3 store), each
under a fresh id the store mints. Retention keeps the
newest 20 versions plus the active one, whatever its age, so a rollback
target is never pruned out from under an operator. Nothing service-side
is cached durably: the name resolver's cache is a bounded 5s per-process TTL and
the blob LRU is in memory, both rebuilt from storage on restart.

## 8. Public surfaces

### Serving plane (`primer/api/routers/svc_serve.py`)

Mounted WITHOUT the `/v1` prefix. `GET /svc/{name}/{path}`:

- name resolution through a 5s-TTL per-process cache
  (`primer/service/serve.py::ServiceResolver`); publish/activate
  invalidate in-process, other replicas converge via the TTL. Unknown
  names are cached too, so the cache is bounded
  (`RESOLVE_CACHE_MAX_ENTRIES`, 1024, oldest evicted first) and expired
  entries are dropped on every store: anyone can mint unknown names;
- `viewer_auth=console` applies `require_user` per request (the auth
  middleware only populates identity); `none` serves anonymously;
- path pick: exact file, else extension-less misses fall back to the
  manifest entry (SPA client routing), misses with an extension 404;
- blobs stream through a 64 MiB LRU with `ETag` = artifact id and an
  immutable `Cache-Control` (a bundle file's id never names new bytes):
  `private, max-age=31536000, immutable` for `viewer_auth=console`, so a
  shared cache never stores a gated bundle and replays it to anonymous
  clients, and `public, ...` only for `viewer_auth=none`. If-None-Match
  returns 304 with the same headers;
- 404s are a friendly HTML page for browsers and
  `application/problem+json` otherwise. The page shows the service name
  and asset path from the URL, so every value is HTML-escaped, and it
  carries `Content-Security-Policy: default-src 'none'; style-src
  'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors
  'none'` (no script at all). It is served on the console origin, so an
  unescaped value would be reflected XSS against the console session;
- every `/svc` response the router builds sets
  `X-Content-Type-Options: nosniff` itself (the app-wide security-headers
  middleware also sets it, but a serve-only or test app must not depend
  on middleware order).

**Same-origin risk (open).** Published bundles are served on the console
origin, so a bundle's own script runs first-party: it rides the console
session cookie and can call `/v1/*` as the viewing operator, which the
reserved manifest tool grants cannot constrain. Only an authenticated API
client or operator with publish access can plant such a bundle, so this is a
hardening gap, not an anonymous exploit. The recommended direction is to serve
`/svc` from a
separate origin (for example `svc.<host>`) whose cookies are not the
console session, with the gateway authenticated by a scoped,
service-bound token; a sandboxed-iframe host is the alternative.
`Content-Security-Policy: sandbox allow-scripts` (no `allow-same-origin`)
on bundle HTML was evaluated and NOT applied: the opaque origin it gives
the page means the `SameSite=Lax` console cookie no longer rides the
page's own asset requests or the `Primer.fn` gateway `fetch`, and the
gateway POST becomes a CORS request the router does not answer, so every
`viewer_auth=console` service and every gateway call would break.

`PRIMER_SERVE_ONLY=1` turns a process into a dedicated serving replica:
only `/svc` plus the always-on observability surface is mounted and no
worker runs. This is the scale-out escape hatch for keeping service
traffic off the control plane.

### Functions gateway (`primer/service/gateway.py`)

The generated `svc__svc_gateway_function` tool accepts `name`, `fn` and required
JSON-object `body` (the function's keyword arguments). The published function
schema still validates those arguments, and the existing sandbox runner executes
the call. Service resolution and console authentication precede body validation
as in REST; tool exposure and approval gates remain in force.

`POST /svc/{name}/_gateway/functions/{fn}` validates the JSON body
against the published schema, loads the source file from artifacts, and
executes in the SAME hardened runner the python toolsets use (fresh
process, rlimits, timeout from the `@primer_tool` decorator). The
context that crosses the boundary is service data only; there is no
session, workspace, or `inform`. Failures map to: 404 unknown
function, 422 schema mismatch, 503 runner unavailable, 500 with the
exception type/message (traceback included only under
`viewer_auth=console`). `GET /svc/_client/primer.js` serves the no-build
client. It exposes `Primer.fn(name, args)` only. `Primer.tool` is planned
for phase 3 and is not available.

The gateway admits a bounded number of calls at once (`limits.gateway_max_concurrent`, default 32, plus an optional
`limits.gateway_max_per_service`): a call over a cap answers `503` with the fixed title "the service is busy, try again shortly" and
`Retry-After: 1` at once, never queueing, because each admitted call is a python process and a `viewer_auth=none` service is anonymous.

### Names, the version pointer and publish limits

`name` is the `/svc/{name}/` URL, so it is unique: create and rename answer `409 service_name_taken` for a held name, and a unique index
(`service_name_uniq`, both backends, created only when no duplicate name exists, otherwise logged and the app check stays the fence) backs it
against a race. Only publish and activate move `active_version_id`, each with a field-scoped `patch_if` on that one field, so a concurrent
`viewer_auth` or description edit survives them; a create or PUT body's `active_version_id` is ignored (the stored value stays), which also stops
a console edit dialog opened before a publish from rolling it back. Bundle validation runs in a worker thread and counts every tar member,
directories included (`MAX_BUNDLE_MEMBERS`, 1000), against its cap.

### Console

The shell reaches services through the `services` overlay (list,
create/edit/delete with the standard modal) and `services::{id}` (Config
plus Versions tabs; activate/rollback; open-app link). The console has no
bundle upload control. Publishing is available today through
`POST /v1/services/{id}/versions` and the generated
`services__publish_service_version` tool, and `system__publish_service` in a workspace session.

## 9. Internal contracts

- **A published version is frozen.** `ServiceFunctionSpec[]` is derived at
  publish precisely so serving never re-parses source; a version's
  behaviour cannot drift from what was validated.
- **A yielding function fails the publish.** The gateway is synchronous,
  so an `@resumes` companion has nowhere to resume to. Rejecting at
  publish is the only point where the author is still present.
- **Docstring anatomy is relaxed, annotations are not.** Annotations build
  the request schema and are mandatory; the descriptions never reach LLM
  context, so requiring them would be ceremony.
- **Renaming a published service is a 409.** The name IS the public URL.
- **`_client` is reserved.** `GET /svc/_client/primer.js` serves the
  no-build client, so no service may claim that name.

## 10. Testing patterns

`tests/model/test_service.py`, `tests/service/test_bundle.py`,
`tests/service/test_serve_resolver.py`,
`tests/toolset/test_python_registration_relaxed.py`,
`tests/api/test_services_crud.py`, `tests/api/test_services_publish.py`,
`tests/api/test_svc_serve.py`, `tests/api/test_svc_gateway.py`,
`tests/ui/test_services_page.py`, and the live-server lifecycle journey
`tests/e2e/test_services_publish_serve.py`.

## 11. Historical decisions

- **Serving is mounted without the `/v1` prefix.** Why: a service is a
  public web app at a URL a person types, not an API resource; putting it
  under the versioned API surface would have tied a user-facing URL to
  the API's own versioning.
- **The name cache is a short TTL rather than an invalidation protocol.**
  Why: publish and activate invalidate in-process, and other replicas
  converge within 5 seconds. A cross-replica invalidation protocol would
  add a coordination dependency to the one plane built to avoid them.
- **The roadmap keeps publishing out of the console.** Today an operator or
  API client publishes through `POST /v1/services/{id}/versions`; there is no
  console upload control. The generated publishing tool accepts a prepared
  archive. The curated workspace tool accepts the directory that contains the app.
