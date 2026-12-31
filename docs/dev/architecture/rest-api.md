# REST API

## 1. Purpose

The REST API is the single HTTP surface in front of every subsystem. `create_app(config)` in `primer/api/app.py`
installs the middleware, mounts every router under `/v1`, serves the console at `/console/` and an MCP server at
`/v1/mcp`, and runs a lifespan handler that builds the runtime before the first request.

This page covers what all routers share: the request path, the error envelope, limits, authentication, the CRUD
factory, the tools generated from routes, and the wiring. Each subsystem's own behaviour is on its page under
[subsystems](../subsystems/).

| Area | Code (under `primer/api/`) |
|---|---|
| App factory, router mounting, middleware | `app.py`, `_app_routes.py`, `_app_middleware.py` |
| Lifespan | `_app_lifespan.py`, `_app_lifespan_phases.py` |
| Config, version, dependencies | `config.py`, `version.py`, `deps.py` |
| Errors, pagination | `errors.py`, `pagination.py` |
| Authentication, body limit | `middleware/` |
| Routers, CRUD factory | `routers/`, `routers/_crud.py` |
| Generated route tools | `route_tools.py` |

## 2. Visual overview

```mermaid
flowchart TD
    Req[HTTP or WebSocket request] --> Auth[AuthMiddleware: sets state.user]
    Auth --> Hdr[request id, console CSP, security headers]
    Hdr --> Limit[body size limit]
    Limit --> Gzip[gzip, bypassed for event streams and stored files]
    Gzip --> Gate[router dependency: require_user or require_admin]
    Gate --> Handler[CRUD factory route or hand-written route]
    Handler --> Store[(Storage)]
    Handler -->|any error| Problem[application/problem+json]
```

## 3. Public surface

### Version and docs

Every router mounts under `/v1` (`API_VERSION`). `APP_VERSION` is read from the installed `primer-ai` distribution
(`0.0.0+dev` in a bare source tree) and appears in OpenAPI and `GET /v1/health`. Swagger (`/v1/docs`), ReDoc
(`/v1/redoc`) and `/v1/openapi.json` are always mounted: the API is exposed whatever the log level, and the console
links to them.

### Errors

Every error is `application/problem+json` with one `ProblemDetails` model (`type`, `title`, `status`, `detail`,
`instance`, `extensions`; `primer/model/problem_details.py`). `type` is a stable relative URI. `_PRIMER_ERROR_MAP`
(`errors.py`) maps each `PrimerError` subclass by class and MRO, so a subclass must be listed before its base.

| Status | `type` under `/errors/` |
|---|---|
| 400 | `bad-request`, `toolset-unreachable` |
| 401 | `authentication-failed`, `auth-required` |
| 403 | `forbidden` |
| 404 | `not-found`, `model-not-found` |
| 409 | `conflict`, `has-children`, `mcp-sign-in-required`, `workspace-refused` |
| 413 | `payload-too-large`, `context-overflow-unrecoverable` |
| 422 | `validation-error`, `unsupported-content`, `dimension-mismatch`, `secret-not-usable` |
| 429 | `rate-limited` |
| 500 | `internal` |
| 502 | `provider-error`, `provider-server-error` |
| 503 | `service-unavailable`, `machine-offline`, `workspace-unreachable` |
| 504 | `network-error` |

- A raw `HTTPException` (every auth refusal, a 404 for an unknown route) renders the same envelope: a string `detail`
  passes through, a dict `detail` is kept key for key under `extensions` with its message as `detail`, and headers
  such as `WWW-Authenticate` survive. The one exception is the `/v1/mcp` auth gate, which is raw ASGI and writes its
  own `{"detail": ...}` body.
- `extensions.request_id` is set on every envelope.
- The catch-all handler is registered for status 500, not for `Exception`: Starlette's outermost error middleware
  reads only status codes.
- A request-validation 422 lists its errors in `extensions.errors` and **never the failing input**, which can be a
  credentialed URL or a config with its key. `without_input` (`primer/common/validation_errors.py`) is shared with the
  system tools, and a static test fails `json.dumps(exc.errors())` anywhere in `primer/`.
- A stored row that no longer decodes (`RowDecodeError`) is a 500 whose text names the model and the row id only,
  never stored values.
- Reads of a session's files (messages, turn log, turn timeline) answer 503 `workspace-unreachable` when the runtime
  does not answer. A log that was never written is an empty 200, a path that is not a file is 400, and anything else
  unexpected stays a 500 (`routers/sessions.py`). An outage is logged with its traceback once per workspace and file,
  then as debug lines, and again every 300 s while it lasts.

`common_responses(*codes)` declares a route's error responses in OpenAPI. Use it.

### Request body limit

FastAPI reads a body before any dependency runs, auth included, so `BodySizeLimitMiddleware`
(`middleware/body_limit.py`) caps it first. A declared `Content-Length` over the cap is 413 before the route runs; a
chunked body is counted and cut off. `extensions` carries `code=payload_too_large` and `limit_bytes`.

| Cap | Default | Setting (`PRIMER_LIMITS__...`) |
|---|---|---|
| Any route | 32 MiB | `MAX_BODY_BYTES` |
| Anonymous caller (applied on top of the route's cap) | 1 MiB | `ANONYMOUS_MAX_BODY_BYTES` |
| `PUT /v1/workspaces/{id}/files` | 128 MiB | `WORKSPACE_FILE_MAX_BODY_BYTES` |
| Canvas events and ops | 64 KiB and 8 MiB, never above the first row | none |
| `PUT /v1/workspaces/{id}/stored_files/content`, which passes the body on as it arrives | no cap | none |

A route may apply a tighter cap of its own (the webhook receiver 1 MB, the collection zip import 32 MiB plus entry and
inflated-size caps, see [knowledge](../subsystems/knowledge.md)).

### Pagination and predicates

- `parse_page`: `?limit` (default 20, 1 to 200), `?offset`, `?cursor`; offset with cursor is 400. `?order_by=field`
  or `field:desc` repeats. `POST /v1/<resource>/find` takes a `FindRequest`: `predicate` (null matches all), `page`
  and `order_by`, the same shapes `Storage[T].find()` takes.
- A cursor that does not belong to the request (its keys are not the `order_by` keys plus `id`) is 400.
- A predicate or `order_by` on a secret-bearing field is 422 (`refuse_secret_fields`, and the storage backends as a
  backstop): the stored row holds the value in clear while reads mask it, so a query on it would reveal it.
  See [storage](storage.md).
- Internal storage-only model fields are not part of the REST surface; only `dump_for_storage` includes them.

### Authentication

`AuthMiddleware` (`middleware/auth.py`) is pure ASGI, so HTTP and WebSocket share it. It tries the signed
`primer_session` cookie, then `Authorization: Bearer` (a SHA-256 lookup in `ApiToken` that rejects missing, revoked and
expired rows), re-reads the user on every request, and treats a disabled user as signed out. It sets `state.user`,
`principal`, `api_token` and `actor`. It never answers 401 itself; the dependencies do. With auth disabled every request
runs as a synthetic system admin.

| Dependency (`deps.py`) | Requires |
|---|---|
| `require_auth` | any signed-in user, else 401 |
| `require_user` | role `user` or `admin`, else 403 `forbidden_role` |
| `require_admin` | role `admin`, else 403 |
| `require_auth_ws`, `require_user_ws` | WebSocket forms; the handler closes 4401 or 4403 |
| `require_scope` | a bearer token carries the scope; cookie sessions pass |
| `require_cookie_session` | no bearer origin, direct or through a generated tool (token management) |

`GET /v1/auth/status` reports `sign_in_method`: `password`, `sso` (with the provider), `api_token` or `auth_disabled`.
A cookie from SSO stops working when its provider is disabled or deleted.

A bearer request stamps `ApiToken.last_used_at` in a background task, at most once a minute per token, with one write in
flight per token and at most 1024 tracked tokens. A failed stamp warns once per minute and never fails the request.

### Calls of an artifact page

An [artifact](../subsystems/artifacts.md) (`/a/<address>`) runs in a frame without an origin: no cookie, no storage, and
no way to `/v1`. The bar around it (`web/src/artifact/`) makes the calls the page asks for, as the person looking at it, with a pass.

- **What a page may do** is what it asked for (`needs`: agents, graphs, tools, collections, single routes, or
  everything) and the viewer allowed. The answer is one row per page and viewer (`ArtifactPermission`), written and
  removed at `/a/_permission/<id>` and only from a browser session, never with a token or a pass; the console lists and
  removes them at `/v1/artifact_permissions` under the same rule. The shell posts back
  exactly what stood in the question; when something else is missing by then, 409 and it asks again.
- **The pass** (`POST /a/_pass/<id>`, bearer `primer_pass_...`, ten minutes) names the page, the viewer, their session
  epoch and the moment they said yes. It is read before the cookie. One that is too old, or whose permission, page or
  viewer changed, stands for nobody: 401 with code `pass-not-good` on every route.
- **`ArtifactGate`** (`middleware/artifact_gate.py`) looks at every call made with a pass before its body is read.
  403 `not-allowed` is for what no page may do whatever was allowed (`primer/artifacts/never.py`: who gets in, tokens,
  approvals, settings of the whole install), and for a route the API does not describe. 403 `missing-item` is for
  what the viewer did not allow or the version they see does not ask for, with the item in `missing`. A WebSocket
  closes 4403. The routes then check the viewer's own access as for any request.
- **The setup** (providers, toolsets, templates, triggers, channels, secrets, model profiles, workers: `SETUP_TAGS`) a
  page may read and never change. What stands there works on after the page is closed, for everybody and without the
  page's limits. Firing a trigger is the one exception: it does what its owner wrote. For the same reason a page creates
  agents and graphs but changes none, and never says what a session runs next (`binding`, `resume`, tool results).
- **Other pages** a page may read and never make or change: what it published would open for others under its viewer's name.
- **What a page brings along** is refused where it is used, for its calls and its runs alike, through
  `Person.artifact_id`: a `${secret:NAME}`, the source of a collection, the overrides and the reply binding of a new
  workspace. A webhook's token is masked for it, also when an admin is looking.
- **A run a page started** carries the page's id in its `PrincipalRef`. The routes and the tools it reaches are held
  to the same list of what no page may do, but it needs no items: it acts as its person, as every run does. It keeps
  the id to its end, also when somebody else answers what it waits for or writes to its session. What a page writes to
  a session takes a turn of its own: it waits for the turn under way, and with files or tools, which the queue cannot
  hold, it is refused with 409 until the session rests.
- **Tools, agents and graphs** a page runs over routes of its own (`page_calls.py`, `page_runs.py`), which only a pass
  opens and the API's description leaves out. The gate lets these through, and each route checks its own item. A tool
  that can run by itself answers at once. When its toolset does not answer, nothing runs: 409 with the reason. One that
  its toolset lists as working on a workspace or waiting, or that needs the yes of somebody else, runs in a session of
  its own. An agent or a graph is a session too, in the viewer's own workspace (`mine`) or in the one the page was made
  in (`artifact`), where everybody who may open that workspace can read it. Only the page that started it reaches it, and
  only for the viewer who started it.
- **An approval** is never the page's to give. For a tool that runs by itself the route answers 202 with a `challenge`,
  and the shell brings it back to `/a/_approve/<id>` with the viewer's session; the record of the decision is written
  first and is what makes it count once. For a run the shell answers over the usual approval route. When the approvers of
  the policy leave the viewer out, the pop-up names who decides. A page that is closed decides nothing. A question that
  goes away while the viewer reads it leaves a note in its place, so no other one comes up under their hand. After a no
  or such a note, the next pop-up can also take back what the page may do. A no counts also once that is taken back.
- **The shell follows runs** (`web/src/artifact/runs.ts`) over one event stream per workspace, however many there are,
  because a browser opens six connections to a server over all its tabs. The stream says when to look, and the state of
  the run says whether it rests. A new stream takes over from the one before it a moment after it opens; what both bring
  is told apart by `seq` and `frame_id`. A session that a refused turn paused rests as `failed`. Text while it is
  written is not sent again, so a page can miss the words from before its stream was open; the text at the end is whole.
- **A new route** is judged by its tag. One under a new tag is refused to pages until the tag stands in one of the
  lists in `never.py`, and `tests/artifacts/test_never.py` fails until then.

### First registration

`POST /v1/auth/register` creates the first account, which is always an admin; once any user exists it is 409
`user_already_exists`. The check and the insert are serialised: the password is hashed first, then
`StorageProvider.migration_lock` is taken and the check repeated, with only one registration waiting on that lock and
the rest queued on a per-app gate. Each wait is bounded by `REGISTRATION_LOCK_WAIT_S` (15 s), past which the answer
is 503 `registration_busy`; once the lock is held the insert runs to completion.

### Session revocation

The cookie carries `ep`, the user's `session_epoch` when it was signed; a mismatch counts as no cookie, so revocation
takes effect on the next request in every process. A password change, an admin reset and
`POST /v1/auth/logout-all` bump the epoch. `POST /v1/auth/logout` only clears the caller's cookie, and bearer tokens
are unaffected.

**Never write a whole `User` row read before an `await`** (the argon2 check): it would put back an epoch that a
concurrent revocation moved. Sign-in routes write single fields through `primer/auth/user_writes.py`, and an epoch
bump is a compare-and-set, retried.

Connections already open are re-checked by `middleware/revalidate.py`: a request still running after
`auth.revalidate_interval_s` (default 5 s, 0 turns it off) gets a watcher that re-reads the user (and the token) from
storage each interval.

- It ends the connection when the user is gone or disabled, the epoch moved, the role was weakened, the cookie's
  lifetime ran out, the token is gone, revoked or expired, or a page's permission was taken back. A WebSocket closes
  4401 `auth_revoked`; an HTTP stream is completed; the app is cancelled and given 5 s.
- A storage error is tolerated twice in a row, then it fails closed for WebSockets and `GET`, `HEAD`, `OPTIONS`
  streams. A write in flight is left to finish.
- A tool call that has already started may run to its end after the connection is cut.

### Sign-in throttle

`LoginThrottle` (`primer/auth/throttle.py`) limits `POST /v1/auth/login` per `(username, client address)`. The first
five attempts in a row are free; after that the next one must wait 2, 4, 8 ... seconds (at most 15 minutes). An
attempt during the wait is 429 `too_many_attempts` with `Retry-After`, decided before the account is looked up, so it
reads the same for any username. An attempt counts when it starts, a success forgets the key, and an idle hour resets
it.

- A second budget counts failed logins per address across all usernames (30 free). No limit is keyed on a username
  alone, so nobody can lock somebody else's account from elsewhere.
- `change-password` has its own throttle keyed on the user id.
- Password hashing runs on a `HashGate` (4 at once, 16 waiting, then 503 `busy`). Passwords are at most 4096
  characters.
- The counts are per API process. The address is the connection's peer, never a forwarded header: behind a reverse
  proxy set `FORWARDED_ALLOW_IPS` so it is the client's. An IPv6 client is keyed on its /64.

With auth disabled, the routes that would mint or revoke sign-in state (register, login, SSO login, link, callback and
unlink) answer 400 `auth_disabled` before touching anything.

### Browser callbacks and SSO providers

- `GET /v1/auth/sso/{id}/login`, its callback and `GET /v1/toolsets/{id}/oauth/callback` are top-level navigations: a
  request that accepts `text/html` gets a 303 to the console with a short result code (never the error message), and
  any other client the JSON or problem document. An SSO link-mode refusal stays JSON. The OAuth callback is public
  and bound to the browser that started it by a nonce cookie ([mcp-oauth](../subsystems/mcp-oauth.md)).
- `return_to` on a sign-in is only followed to a path on this server (`primer/api/return_to.py`); the console applies the same rule
  to its own `?return_to=` after a password sign-in.
- An enabled OIDC provider is a button on the sign-in screen, so the router refuses a dead one: a discovery URL that
  is not a full http(s) URL is 422 `discovery_url_invalid`, and enabling a provider, or changing an enabled one's URL,
  fetches the document first (422 `discovery_failed`). A disabled provider saves without a fetch, so an IdP outage
  never blocks a rename. Documents are cached for up to an hour.

### Other routes

- `GET /v1/workspaces/{wid}/tap`: a read-only SSE stream, resumable from `Last-Event-ID` or `?cursor=`
  ([sessions](../subsystems/sessions.md)).
- `GET /v1/health` answers 200 whenever the process serves HTTP. `GET /v1/ready` makes one database round-trip (3 s
  bound, 503 on failure). No Kubernetes probe uses `/ready`: with one API replica, failing readiness on a database
  blip would take the service down.
- `post_quantum_tls` in `GET /v1/health` says whether primer's TLS library offers a post-quantum key exchange
  (`primer/common/tls.py`). OpenSSL does so from 3.5 on, which the image has. Git, the agent programs primer starts and
  the DuckDuckGo search bring TLS libraries of their own. Primer does not end TLS itself,
  so what a browser gets depends on the proxy in front, which needs a TLS library that knows X25519MLKEM768 too.
- `/v1/mcp` (Streamable HTTP): the gate only refuses anonymous callers. The `mcp` scope and the `restricted` floor are
  checked per call (`invoke_exposed`, `primer/mcp/dispatch.py`). `tools/call` resolves a scoped id through a map cached
  on `McpExposure.updated_at` (`build_routing_map`), so **a change that makes a new id callable must move that stamp**;
  validation passes `use_cache=False`.

### Generated route tools

A route that carries `RouteToolMetadata` publishes a tool, unless its declaration says a hand-written (curated) tool
owns the operation or that it is a reviewed skip (human sign-in). The provider id comes from the resource and the tool
id from the operation; a collision fails app construction. Mutating generated tools are not interruptible unless
declared so, and count as writes for the seeded approval policies, which are created switched off.

**Dispatch.** A generated tool sends an in-process ASGI request through the whole app, so validation, dependencies,
access checks and errors are the REST ones.

- The request is trusted only through a private object marker that no header or serialised request can create.
- It carries the acting person, whose `User` row is re-read: missing, disabled or role-changed is refused. A call with
  no person gets no identity.
- A call initiated by a bearer token or an MCP client stays an `api_token` actor, so it is recorded as one and cannot
  manage API tokens.
- A path argument that is empty, `.`, `..` or contains `/` is refused (`route-tool-invalid-path-argument`; only a
  `{param:path}` segment may contain `/`), so the request reaches the route the tool names.
- `calling_session_id(request)` gives the calling tool's session, from that trusted scope only, never from the path,
  body or headers. It is provenance, not authorisation.
- Bounds: 30 s per dispatch, 1 MiB per response, no recursive dispatch, one audit record without arguments. A stream
  that fails after it started is `route-tool-stream-failed`, without the exception text.

A handler that reads `Request.json()` or `Request.body()` must declare `openapi_extra.requestBody`, or its tool has no
body argument (binary uses `string/binary` with `application/octet-stream`, exposed as base64). Signed webhook bytes
must not be re-encoded as JSON.

The blueprints are compiled once per route contract and cached; each app gets its own fresh tool objects, so one app
cannot change another's.

**Coverage.** `coverage_projection(app)` classifies every OpenAPI operation as `generated`, `curated`, `skip` or `gap`.
`tests/tooling/test_tools_universal_m5_frozen_contract.py` pins no gaps and the exact counts, so a new route needs a
declaration and a restamp. At boot `validate_curated_route_declarations` (after `app.state.provider_registry` is set)
refuses a curated id that names no live built-in tool.

**Catalogue.** `GET /v1/tools/catalogue` lists every reachable tool with `origin`, `reference_path`,
`default_approval` and `operation`, plus the reviewed `skips`. Items are not filtered by role (it is a picker), but
admin operation mappings are hidden from non-admins, and only admins get `coverage_counts` and per-tool `exposure`.
A provider that does not enumerate within 10 s is skipped.

## 4. How to add a new implementation

Most stored entities get their routes from `make_crud_router` (`routers/_crud.py`).

1. Define the `Identifiable` model and its `Storage[T]` dependency in `deps.py`.
2. Call `make_crud_router(model_cls=..., storage_dep=..., plural=..., tag=...)`: create (201), get, put (body id must
   match), delete (204), list and find.
3. Use the declarative options instead of hooks:

| Option | What it adds |
|---|---|
| `managed_by_field` | 422 when a create sets the field, 409 on update or delete of a managed row |
| `references` | 409 before deleting a row that others still name |
| `cdc_kind` | storage emits create, update and delete events (the system collection follows them) |
| `scope_field` with `parent_path_segment` | routes nested under a parent (unused today) |
| `owned`, `grantable`, `row_guard`, `list_filter` | per-row access ([access-control](access-control.md)) |
| `tool_declaration` | which of the six verbs are generated and which curated tools own the rest |

4. Add `on_pre_create` / `on_pre_update` / `on_pre_delete` / `on_pre_delete_id` (runs before the lookup, for reserved
   ids) or post-write hooks. **The automatic guards run first**, so a router that opted in cannot lose them.
5. Mount it in `_mount_routers` (`_app_routes.py`) with `require_user` (a feature) or `require_admin` (provider and
   system configuration), and declare errors with `common_responses`.

Hand-write a router for anything that is not CRUD, reusing `parse_page`, `FindRequest`, `common_responses` and the
`Q[Model]` predicate builder (`primer/storage/q.py`).

**A 204 has no body.** Return `Response(status_code=204)`, never `JSONResponse(status_code=204, content=None)`: the
latter writes `null`, which errors in uvicorn and breaks the keep-alive connection. A test fails the pattern anywhere
in `primer/`.

### Masked secrets

A `GET` serves secrets masked and `PUT` replaces the row, so a client writing a row back unchanged would store the
mask.

- A provider-shaped router wires `preserve_masked_secrets_on_update`; the system `update_*` tools call the same
  `preserve_masked_secrets`.
- A mask is restored only for the same origin (scheme, host, port). A served mask sent with another origin is 422 for
  every caller, admins included: re-enter the secret.
- A create that carries a served mask is 422 (`refuse_served_masks`); a create has nothing to restore from.
- A channel provider's router restores first and validates after, so a stored token passes its token rule.
- Some toolset writes are admin only (`toolset_admin_reason`), and an accepted change of an OAuth toolset's URL or
  OAuth settings removes the shared sign-in.

### Deletes blocked by references

The query for what blocks an agent's or a graph's delete is declared once in `primer/storage/references.py`
(`AGENT_REFERENCES`, `GRAPH_REFERENCES`: graphs, live sessions, trigger subscriptions, disabled ones too), and both
the routes and the system delete tools are built from it.

- The check is not atomic with the delete.
- The agent named by `SystemState.default_agent_id` cannot be deleted unless it is the seeded `primer`;
  `POST /v1/setup/seed` or a restart re-stamps the default.
- A graph row the model cannot decode blocks **every** agent and graph delete, and no API can read it. The log warns
  `references: a graph row (after g-2) cannot be decoded`; the corrupt row is the first after that id in id order, in
  table `graph` (columns `id`, `data`). Repair or delete it in the database
  (`tests/storage/test_references_graph_walk.py` holds the SQL).

### Tools and routes share the write checks

The system toolset's generic `create_`, `update_` and `delete_` tools carry the same guards as the routes
(`CrudGuards`, `primer/toolset/_system_guards.py`), and the `crud` toolset reuses the same factory and declarations;
the factory's default is no guards, and a test requires `guards=` on every call. Reserved ids
(`RESERVED_TOOLSET_ROW_IDS`) are one definition for both. A tool update that sets the managed field on a row that has
none is refused, which is stricter than REST.

Field rules are functions that raise `EntityCheckError` (`primer/common/entity_checks.py`), run by the router hooks
and by the tools:

| Module | Rules |
|---|---|
| `agent/approval_checks.py` | one policy per `(toolset_id, tool_name)`; Rego compiles; an LLM judge names a stored provider and a model it publishes |
| `toolset/toolset_checks.py` | python source must register; `source_version` is server-owned |
| `model_profile/checks.py` | the provider exists; an aggregate names two or more existing single profiles; a member cannot become an aggregate |
| `channel/checks.py` | the provider exists, the platform matches, and `(provider_id, external_id)` is unique |
| `knowledge/checks.py` | `Collection.system` is platform-owned (403); a new graph or collection id is `[a-z0-9._-]+`, not `.` or `..`; new collection ids may not start `_internal_` or be `system` |
| `agent/agent_checks.py` | a new id matches `AGENT_ID_PATTERN`; the description is not blank; the profile and toolsets exist (an update refuses only a reference it adds) |
| `object_store/checks.py` | `artifact-storage-default` stays `db` |

- Id rules apply on create only, so older rows stay editable. The platform writes its own reserved rows straight to
  storage.
- Agent id and description answer a request-validation 422 at `body.id` or `body.description`
  (`agent_id_invalid`, `agent_description_blank`), which the console form reads; a missing profile or toolset answers
  422 `{error, field, message}`.
- `artifact-storage-default` must stay the database backend because every artifact without a location row is read from
  the database: the 422 carries `error: object_store_default_must_be_db`, `field: provider`, and the tools answer
  `validation-error`.
- The toolset router's reachability probe for HTTP and SSE MCP toolsets is not run by the tools.

## 5. Existing implementations

- **CRUD factory:** LLM, embedding, cross-encoder and toolset providers, model profiles, agents and graphs,
  collections and documents, semantic search, web search and fetch, speech, object store, channels and channel
  providers, tool approval policies, events, secrets, OIDC providers, workspaces.
- **Hand-written:** auth, sessions, yields and waits, triggers, workers, capabilities (computed from what is
  importable), health, the tap, turn logs.
- **Reserved-id guards:** the auto-bootstrapped provider rows reject create with 409 and delete with 403
  ([auto-bootstrap](auto-bootstrap.md)).
- **Cross-process invalidation:** provider and channel edits publish a hint after commit, and each process drops its
  cached adapters ([channels](../subsystems/channels.md), [object-store](../subsystems/object-store.md)).

## 6. Wiring

**Middleware.** Outermost first: auth, request id, console CSP, security headers, artifact gate, body limit, gzip.

- Gzip is skipped for `/v1/mcp` and `/v1/events/stream`, which buffering would break, and for stored files, which would
  lose their length and byte ranges.
- `X-Request-Id` is honoured when it is at most 100 safe characters, else minted, and always echoed.
- A client that leaves before a stream's first chunk is answered as an empty 499, not logged as an error.
- The console gets a strict CSP (no inline or eval scripts). `GET /` redirects to `/console/`. `/metrics` is mounted
  when metrics are on and needs an admin unless `observability.metrics_public`.

**Role tiers.** Feature routers take `require_user` and configuration routers `require_admin`, so a `restricted` user
reaches no entity route. The global settings (web search and fetch, speech, object store, canvas, MCP exposure)
are split by verb with `read_write_routers`: reads at the user tier with secrets masked (for a non-admin without the
last characters or URL userinfo), writes, `find` and tests for admins. Public: health, worker reads, auth, SSO, the
MCP OAuth callback, webhooks, the canvas frame routes (a signed URL is their credential, [canvas](../subsystems/canvas.md)),
links to stored files (the route sends a visitor without a session to sign in, [stored-files](../subsystems/stored-files.md))
and the remote machine routes (their own credentials). In `RuntimeMode.WORKER` only health, workers, auth, SSO and the
OAuth callback mount.

**Lifespan.** `_make_lifespan` builds, in order: storage, its schemas and data migrations, the first-boot
auto-bootstrap, the channel, workspace and provider registries and built-in toolsets, the scheduler, event bus,
coordinator and claim engine, the timers, sweepers and watchers, the tap router, then recovery of leases and
deliveries, the curated-tool check, the worker pool and the MCP mount. **Recovery runs before the worker pool
starts.** The `Depends` helpers in `deps.py` read these from `app.state`; a missing optional subsystem is its own 503
or `ConfigError`.

**Config.** `AppConfig` reads `PRIMER_` environment variables (`__` nests) with precedence: init arguments,
environment, the TOML file at `PRIMER_CONFIG_PATH`, `.env`, secrets file. `primer api` loads `--config` or
`~/.primer/config.yaml` and passes it as init arguments, so **a YAML value beats an environment variable**;
`python -m primer.api` skips the YAML. With nothing set it boots on SQLite at `~/.primer/db/data.sqlite`.
The API binds `127.0.0.1` by default, because the first registration mints an admin; the Docker entrypoint sets
`PRIMER_HOST=0.0.0.0`, and a Kubernetes pod that replaces the entrypoint must set it itself.

## 7. Testing patterns

Router tests are under `tests/api/`. `tests/_support/app.py` gives `create_test_app` (the app without its lifespan);
`tests/api/conftest.py` gives the fake storage and registries and the `app` and `client` fixtures. CRUD factory options are in `tests/api/routers/`. Cross-process behaviour (the
invalidation bus, rate limits, claims) is in the two-process harness under `tests/distributed/`.

## 8. Historical decisions

- **One FastAPI factory and lifespan**, so OpenAPI comes from the code and every process wires up the same way.
- **RFC 7807 with relative type URIs**, so clients branch on the type without a hosted ontology.
- **`ProblemDetails` lives in `primer/model/`**, so turn logs and CLI exits can use it without importing `primer.api`.
- **Find is a POST body with the storage layer's own shapes**: predicate trees do not fit query strings.
- **API tokens are hashed with SHA-256, not argon2**: they are 256-bit random, so a stolen hash cannot be guessed.
- **Cookie first, then bearer**, because the cookie is the console's hot path. A cookie session carries the user's full
  authority; a token carries scopes and can never mint tokens.
