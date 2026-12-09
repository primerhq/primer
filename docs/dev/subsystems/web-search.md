# Web search

## 1. Purpose

The web-search subsystem owns live web retrieval for agents: it turns a free-text
query into a ranked list of `title` / `url` / `snippet` hits drawn from an
external search engine. It covers four concerns:

- The **`WebSearchProvider` entity** and its per-row `WebSearchRegistry`, which
  promote a search backend (DuckDuckGo, Tavily, Firecrawl, Exa) into an
  operator-managed CRUD row rather than a single hard-coded backend.
- The **`ActiveWebSearchConfig` singleton**, which names the live provider (single
  mode) or an ordered fallback chain (aggregated mode) that every search call
  routes through.
- The **`WebSearchService`**, which reads the active-config singleton, resolves the
  provider, and dispatches the query (walking the fallback chain on failure).
- The **`web__web_search` MCP tool** (and its toolset siblings `web__web_fetch`
  and `web__http_request`), exposed through the built-in internal `web` toolset
  that agents call. `web__download` belongs to the same toolset but is
  `requires_workspace` (workspace-only, resolved through the `workspace_registry`)
  and is never MCP-exposable: `is_exposable` refuses it (`needs_workspace`).

The `web` toolset is built by a factory at app lifespan and stamped on
`app.state.web_toolset`. This subsystem defines the web-search half of that
toolset and the provider model behind it.

## 2. Conceptual model

A `WebSearchProvider` row describes one backend (a provider-type enum plus a
discriminated config that may carry an API key). The `ActiveWebSearchConfig`
singleton names which provider rows are live: in single mode it points at one
`provider_id`; in aggregated mode it holds an ordered `provider_ids` list tried as
a priority fallback chain. The `web__web_search` tool dispatches every call through
the `WebSearchService`, which consults the active config, resolves each named
provider to a live `WebSearchAdapter` via the `WebSearchRegistry`, and runs the
query.

```mermaid
erDiagram
    WebSearchProvider ||--|| WebSearchAdapter : "registry constructs per row"
    ActiveWebSearchConfig }o--|| WebSearchProvider : "names (single provider_id)"
    ActiveWebSearchConfig }o--o{ WebSearchProvider : "names (aggregated provider_ids)"
    WebSearchService ||--|| ActiveWebSearchConfig : "reads singleton (5s TTL)"
    WebSearchService ||--|| WebSearchRegistry : "resolves adapters"
    WebSearchRegistry ||--o{ WebSearchAdapter : "caches one per row id"
    WebSearchTool ||--|| WebSearchService : "web__web_search delegates"
```

The entities:

- `WebSearchProvider` (`primer/model/web_search.py`) is `Identifiable` with a
  `provider_type` discriminator (`WebSearchProviderType`: `DUCKDUCKGO`, `TAVILY`,
  `FIRECRAWL`, `EXA`) and a discriminated `config` union (`DuckDuckGoConfig |
  TavilyConfig | FirecrawlConfig | ExaConfig`); a `model_validator` enforces that
  the config kind matches the outer `provider_type`.
- `ActiveWebSearchConfig` (`primer/model/web_search.py`) is the singleton row at id
  `_active_web_search_config`, whose `config` is a discriminated union
  (`SingleProviderConfig | AggregatedProviderConfig`) on `mode`.
- `WebSearchAdapter` (`primer/web_search/adapter.py`) is the backend ABC with an
  abstract async `search(query, count, safe_search)` and a default no-op
  `aclose()`; `SearchHit` (`title`, `url`, `snippet`) is the result type.
- `WebSearchRegistry` (`primer/api/registries/web_search_registry.py`) caches one
  `WebSearchAdapter` per provider row id.
- `WebSearchService` (`primer/web_search/service.py`) is the single dispatch object
  the `web__web_search` tool handler depends on.

## 3. Architecture patterns implemented

- **Provider pattern (registry + factory).** The `WebSearchProvider` entity, the
  `WebSearchRegistry`, and the `default_web_search_factory` follow the same per-row
  cache + lazy-construct + `invalidate` / `aclose` discipline as the LLM and
  semantic-search providers; the registry mirrors `SemanticSearchRegistry`. See
  [provider-pattern.md](../architecture/provider-pattern.md). `WebSearchRegistry`
  runs the storage lookup and factory call outside its `asyncio.Lock` and
  `aclose()`-es the race-loser; `default_web_search_factory` lazy-imports each
  adapter so the API-key-bearing backends stay off the import graph for installs
  that do not use them.
- **Auto-bootstrap.** The reserved `DuckDuckGo` provider row and the
  `ActiveWebSearchConfig` singleton are seeded at first boot (DDG row first, then
  the singleton that references it) so web search works zero-config. See
  [auto-bootstrap.md](../architecture/auto-bootstrap.md).
- **REST API conventions.** Provider CRUD mounts under `/v1/web_search_providers`
  via `make_crud_router` with reserved-id guards and a cascade-block on delete; the
  singleton is a dedicated GET / PUT pair under `/v1/web_search_active_config`. See
  [rest-api.md](../architecture/rest-api.md).
- **Storage abstraction.** Provider rows and the active-config singleton persist
  through the generic `Storage[T]` interface; the registry and service take the
  per-type `Storage` handle (not the `StorageProvider`) at construction.
- **Adjacent subsystem.** The `web` internal toolset (the `web__web_search`,
  `web__web_fetch`, `web__http_request` and `web__download` tools and their
  `InternalToolsetProvider` wiring; `download` is `requires_workspace` and is
  registered only when the factory gets a `workspace_registry`, which the app
  lifespan does, and its handler resolves the workspace through it; a
  `requires_workspace` tool is refused by `is_exposable` (`needs_workspace`,
  `primer/mcp/safety.py`), so `download` is never MCP-exposable) is built at
  lifespan and registered on the app state.

## 4. Code layout

- `primer/model/web_search.py`: `WebSearchProviderType`, the four config classes
  (`DuckDuckGoConfig`, `TavilyConfig`, `FirecrawlConfig`, `ExaConfig`), the
  `WebSearchProviderConfig` discriminated union, the `WebSearchProvider` row, the
  `WebSearchMode` / `SingleProviderConfig` / `AggregatedProviderConfig` /
  `ActiveWebSearchConfig` singleton family, and the constants
  `RESERVED_WEB_SEARCH_IDS = {'DuckDuckGo'}` and
  `ACTIVE_WEB_SEARCH_CONFIG_ID = '_active_web_search_config'`.
- `primer/web_search/adapter.py`: the `WebSearchAdapter` ABC, `SearchHit`,
  `SafeSearchLevel`, and the named exceptions `WebSearchUnavailable` /
  `WebSearchProviderError`.
- `primer/web_search/__init__.py`: public re-exports (`SafeSearchLevel`,
  `SearchHit`, `WebSearchAdapter`, the two exceptions).
- `primer/web_search/duckduckgo.py`: `DuckDuckGoAdapter` (keyless, wraps the
  `ddgs` library).
- `primer/web_search/tavily.py`, `primer/web_search/firecrawl.py`,
  `primer/web_search/exa.py`: the three keyed REST adapters.
- `primer/web_search/service.py`: `WebSearchService`.
- `primer/web_search/active_config.py`: `unknown_provider_ids`,
  `unknown_ids_message` and `save_active_config`, the active-config check and
  singleton write that the PUT route and the `set_web_search_active_config`
  tool share. `primer/web_fetch/active_config.py` is its web fetch twin.
- `primer/api/registries/web_search_registry.py`: `WebSearchRegistry` and
  `default_web_search_factory`.
- `primer/api/routers/web_search.py`: the CRUD router, the `_test` / `_types`
  helpers router, and the singleton GET / PUT router.
- `primer/toolset/web/__init__.py`: `build_web_toolset` factory.
- `primer/toolset/web/tools.py`: `WebSearchArgs` / `WebFetchArgs` / `HttpRequestArgs` /
  `DownloadArgs`, the descriptor factories, and the async handlers.
- `primer/toolset/_system_web.py`: `web_active_config_tools`, the four
  `system` tools that read and set the web search and web fetch active
  config (registered by `build_system_toolset`).
- `primer/toolset/internal.py`: `InternalToolsetProvider` (the immutable static
  registry the `web` toolset is built on).
- `primer/api/app.py`: `_bootstrap_web_search` plus the lifespan wiring that
  constructs the registry, service, and toolset.
- `ui/components/provider-catalog.jsx`: the `web_search` class on the unified
  provider catalog page (`view=platform:providers:web_search`): the provider
  cards and nothing above them (the active config is set on Platform › Web). The
  console create and edit work against this model because the catalog's
  `save()` names the body through `PC_wireBody` (`provider-form.jsx`): the
  form's `provider` becomes `provider_type` and the config gains the
  `type` discriminant; `openEdit` seeds the draft through
  `PC_draftFromRow`, which maps the row's `provider_type` back onto the
  form's `provider`. The old console body `{id, provider: "tavily",
  config: {api_key}}` was a 422: `provider` is not a model field and the
  config had no `type` (design 13.4).
- `ui/components/web-settings.jsx`: `WEB_SettingsPage`, the Platform › Web page
  (`view=platform:web`), where everyone reads the web search and web fetch active
  config (the reads are user tier with secrets masked, ACL-P4 Task 9) and an admin
  sets it (mode, and the default or the ordered list) and registers and edits the
  fetchers; a non-admin sees the same page with the write controls disabled and
  "Only an admin can change this" under them. `WEB_ActiveConfigSection` draws one
  setting.

## 5. Data model

- `WebSearchProvider`: `id`, `provider_type` (`WebSearchProviderType`), `config`.
  `provider_type` is a redundant outer copy of `config.type` (easier to query on);
  the `model_validator` rejects a row whose config kind does not match. The config
  union is discriminated on `type`.
- `DuckDuckGoConfig`: empty (no API key); present as a class so the union can
  dispatch on `type`. `TavilyConfig`, `FirecrawlConfig`, `ExaConfig` each carry a
  required `api_key: SecretStr`, so list / get REST responses redact the value
  while the storage round-trip preserves plaintext (the `LLMProvider` pattern).
- `ActiveWebSearchConfig`: singleton row at id `_active_web_search_config`; its
  `config` is a union discriminated on `mode`. `SingleProviderConfig` carries one
  `provider_id` (`min_length=1`); `AggregatedProviderConfig` carries
  `provider_ids` (`min_length=1`) with a `field_validator` that dedupes while
  preserving order, so `['A','B','A']` persists as `['A','B']`.
- `SearchHit` (`primer/web_search/adapter.py`): `title`, `url`, `snippet`
  (defaults to empty). Wire-shape locked: it is exactly what the `web__web_search`
  tool serialises.
- `WebSearchArgs` (`primer/toolset/web/tools.py`): `query` (`min_length=1`),
  `count` (default 5, `ge=1`, `le=25`), `safe_search`
  (`Literal['off','moderate','strict']`, default `moderate`).
- `HttpRequestArgs` (sibling `http_request` tool): `url` (`HttpUrl`), `method`
  (HTTP verb literal, default `GET`), optional `headers` (`dict[str, str]`),
  optional `body` (str), `timeout_seconds` (default 30.0, `gt=0`, `le=300`).
- **A response body is read as a stream, only up to its cap, bounded per decode step, under one total deadline (architecture review A-10).** `http_request` (default cap 1 MB), `download` (its byte cap; a file over it is refused, nothing written) and the `local` web-fetch adapter (`DEFAULT_RAW_BYTE_CAP`, 5 MiB) read through `primer/common/bounded_read.py::read_capped`. The old code read the whole body (`response.content`) and only then trimmed it. Bounded means: the cap counts DECODED bytes AND every decode STEP is bounded. httpx decodes each raw chunk whole (one `decompress` call, no `max_length`, one decoder per `Content-Encoding` layer), so one 32 KB gzip chunk was one 32 MiB step and `gzip, gzip` with a body of under 2 KB was a gigabyte; `read_capped` reads the RAW chunks (`aiter_raw`) and inflates them itself with `zlib.decompressobj.decompress(data, room + 1)`, so a step never yields more than the room under the cap plus the one byte that says more followed. It accepts identity or exactly ONE `gzip` / `deflate` layer (deflate zlib-wrapped, or raw as some servers send it); every other `Content-Encoding` (`br`, `zstd`, a stacked `gzip, gzip`, anything unknown) raises `UnsupportedContentEncoding` as soon as the first chunk of a non-empty body arrives (a HEAD reply, a 204 or a 304 names the coding and sends no body, and is not refused): an explicit allow-list, not httpx's `SUPPORTED_DECODERS`. A compressed stream is decoded to its END and no further: zlib files everything after the end of a stream in `unused_data` and copies it again on every call, so feeding a finished decoder was unbounded memory and quadratic time on the loop thread (and a second gzip member was silently dropped). A finished decoder is never fed again; bytes after the end (trailing data, a second member) raise `httpx.DecodingError: data after the end of the compressed body`, and a body that ends BEFORE its end-of-stream marker (a dropped connection under connection-close framing) raises `the compressed body ends before its end-of-stream marker`, so a truncated gzip is neither returned nor written. The RAW bytes are bounded too, to a little over the cap (`_raw_ceiling`: the cap, an eighth more, 64 KiB; an honest body is no larger on the wire than what it decodes to): a gzip header whose file name never ends decodes to nothing for as long as the server sends, and the decoded cap never sees it; past the ceiling it is `the compressed body is larger than the cap allows`. `read_capped` returns a `bytearray` (no second copy on the way out; `.decode()`, `write_bytes` and `b64encode` take it); its `is_stream_consumed` branch (a body already read and decoded whole by whoever built the response) is for test doubles and buffering transports, never for the network streams the tools get. `download`'s `max_bytes` argument LOWERS the fixed 100 MB cap (`build_web_toolset`'s `download_byte_cap` default, which nothing wires from `AppConfig`) and never raises it (`min(max_bytes, byte_cap)`; it used to replace it, so `max_bytes=2**40` let a 255 KB gzip write 256 MiB, and a value past a C `ssize_t` was an uncaught `OverflowError`). httpx builds the redirect URL for EVERY 3xx, even with redirects not followed, and raises on a Location it cannot join: `httpx.InvalidURL` (a redirect to `data:...`; not an `HTTPError`) and `idna.IDNAError` (an `xn--` host such as `http://xn--/`, `http://xn--zz-/x` or `https://xn--a.com/`; a `UnicodeError`, not an `HTTPError` or an `InvalidURL`). The three tools catch `InvalidURL` and `UnicodeError` beside the transport errors and answer a failed request (`WebFetchUnavailable` for the adapter, so an aggregated chain falls back); an exception that is not a `PrimerError` would fail the whole turn instead. The tools send `Accept-Encoding: gzip, deflate` (an agent's own `Accept-Encoding` to `http_request` is its own). A body that does not decode is an `httpx.DecodingError`, i.e. a failed request. `timeout_seconds` (and the adapter's `timeout`) is the deadline of the WHOLE call, request and body, through `asyncio.timeout`: httpx's own timeouts are per operation, and a body that drips a byte at a time never trips them. On the deadline `http_request` answers `http-request timed out after Ns` (and logs it with the url, method and timeout), `download` answers `download timed out after Ns; nothing was written` (the same `asyncio.timeout` around its stream and `read_capped`; `download_timeout_seconds` of `build_web_toolset` / `make_download_handler(timeout_seconds=...)`, a fixed default of 300 s set by the caller, and no argument of the tool: like the 100 MB byte cap it is a bound the agent cannot change, but nothing wires either from `AppConfig` today, and both `build_web_toolset` call sites, `app.py` and `_app_lifespan.py`, take the defaults) and the adapter raises `WebFetchUnavailable` (transient, so an aggregated chain tries the next provider). The adapter judges the status before it reads anything, so the body of an error page is not read, and it follows redirects BY HAND (`follow_redirects=False`, at most 10 hops, each a streamed request on the same guarded client, so every hop passes the egress guard on its own connection and the body of a 3xx is never read: `follow_redirects=True` makes httpx read each 3xx body in full). The remote web-fetch and web-search adapters (Jina, Firecrawl, Exa, Tavily) read their reply through `primer/web_fetch/adapter.py::send_capped`, which streams it through `read_capped` and stops at `MAX_RESPONSE_BYTES` (8 MiB; review 7.5), so a runaway reply is never held whole. 8 MiB is far above the 100 KiB `DEFAULT_MAX_CHARS`, so an explicit large `max_chars` still gets its content. A reply cut at the cap: Jina's plain markdown is kept and ends with `[response truncated: ...]`; the JSON providers cannot parse a cut body, so they raise `WebFetchUnavailable` / `WebSearchUnavailable` (an aggregated chain moves on to the next provider). An unsupported `Content-Encoding` is a transport failure like any other (the requests send `Accept-Encoding: gzip, deflate`). Not bounded: a workspace `FileSource` url still reads a whole response (ticket 01a11d33-2655).
- `RESERVED_WEB_SEARCH_IDS = {'DuckDuckGo'}` gates the router create / delete
  paths; `ACTIVE_WEB_SEARCH_CONFIG_ID = '_active_web_search_config'` is the
  underscore-prefixed singleton id (matching the `_internal_collections_config`
  convention).

## 6. Lifecycle

A web search call enters through the `web__web_search` tool handler, which
validates `WebSearchArgs` and delegates to `WebSearchService.search`. The service
resolves the cached active config (5s TTL), then in single mode routes to one
adapter (errors propagate) or in aggregated mode walks `provider_ids` in priority
order, skipping a provider on `NotFoundError` / `WebSearchProviderError` /
`WebSearchUnavailable` and surfacing a final `WebSearchUnavailable('all N
providers failed: ...')` only when every provider fails with a known class.
Unknown exception classes propagate immediately so programmer bugs are not
swallowed.

```mermaid
sequenceDiagram
    participant Tool as web__web_search handler
    participant Service as WebSearchService
    participant Storage as Storage[ActiveWebSearchConfig]
    participant Registry as WebSearchRegistry
    participant Adapter as WebSearchAdapter
    participant Engine as Search engine

    Tool->>Tool: validate WebSearchArgs
    Tool->>Service: search(query, count, safe_search)
    Service->>Storage: get active config (5s TTL cache)
    Storage-->>Service: SingleProviderConfig or AggregatedProviderConfig
    loop each provider_id (single = one)
        Service->>Registry: get(provider_id)
        Registry-->>Service: cached or freshly-built adapter
        Service->>Adapter: search(query, count, safe_search)
        Adapter->>Engine: backend query
        Engine-->>Adapter: raw results
        Adapter-->>Service: list[SearchHit] (or known exception -> skip)
    end
    Service-->>Tool: list[SearchHit]
    Tool-->>Tool: JSON-serialise hits (ensure_ascii=False)
```

Notes on the stages:

- The handler (`make_web_search_handler`, `primer/toolset/web/tools.py`) translates
  argument-validation failures into `BadRequestError`, surfaces
  `WebSearchProviderError` as `ToolCallResult(is_error=True, output='web-search not
  available: ...')` logged at WARN and `WebSearchUnavailable` as
  `ToolCallResult(is_error=True, output='web-search failed: ...')` logged at INFO,
  and JSON-serialises the hits.
- `WebSearchService._load_active_config` uses an `asyncio.Lock` plus a monotonic
  timestamp for the 5s TTL; a missing singleton raises `WebSearchProviderError`.
- Provider lifecycle: `WebSearchRegistry.get(id)` lazy-resolves the row and calls
  the factory outside its lock, caching the adapter; concurrent gets for one id may
  construct twice but only one wins the cache and the loser is `aclose()`-ed.
  `invalidate(id)` and `aclose()` close instances best-effort.
- App lifespan order (`primer/api/app.py`): storage is ready, then
  `_bootstrap_web_search` runs (idempotent: DDG provider row first, then the
  singleton pointing at it via `SingleProviderConfig`), then `WebSearchRegistry`
  and `WebSearchService` are constructed and stashed on
  `app.state.web_search_registry` / `app.state.web_search_service` so router hooks
  can reach them, then `build_web_toolset(web_search_service=...)` is called and
  stamped on `app.state.web_toolset`. Shutdown calls `registry.aclose()`
  best-effort.

## 7. Persistence

Provider rows and the active-config singleton persist through the generic
`Storage[T]` interface with no special semantics. API-key fields are `SecretStr`,
so REST GET / list responses redact the value while the storage round-trip
preserves plaintext. There is no on-disk index or local store for this subsystem:
the adapters call out to external engines on every search; the `WebSearchRegistry`
cache is in-memory only and is dropped on `invalidate` / `aclose` / process
restart. The active-config singleton is the only durable per-deployment selection
state; the `WebSearchService`'s 5s TTL cache is an in-process read-through copy of
it.

## 8. Public surfaces

REST (`primer/api/routers/web_search.py`, all under `/v1`):

- `/v1/web_search_providers`: `WebSearchProvider` CRUD via `make_crud_router`.
  `POST` at the reserved id `DuckDuckGo` returns 409; `DELETE` on it returns 403;
  `DELETE` of a row referenced by the active config returns 409 (`cascade_blocked`,
  `referenced_by=_active_web_search_config`); `on_update` / `on_delete` invalidate
  the registry.
- `POST /v1/web_search_providers/_test` (its error text, like the speech and web fetch `_test` routes', has URL credentials masked: `primer/api/routers/_probe_text.py`): builds a transient adapter from a draft,
  runs `search(query='primer', count=1, safe_search='moderate')`, returns
  `{ok, hits}` or `{ok=false, error}`.
- `GET /v1/web_search_providers/_types`: returns the per-type `config_fields`
  map for the UI form. The helpers router mounts before the CRUD router so these
  literal paths beat the `{id}` catch-all.
- `GET /v1/web_search_active_config`: reads the singleton; returns 503
  `subsystem_not_bootstrapped` if missing (never lazy-creates).
- `PUT /v1/web_search_active_config`: validates every referenced provider id
  exists (422 `unknown_provider_ids` with the bad-id list otherwise), writes, then
  calls `service.invalidate_active_config()`. The check and the write are
  `primer/web_search/active_config.py`, shared with the set tool below;
  `PUT /v1/web_fetch_active_config` does the same through
  `primer/web_fetch/active_config.py`.

Agent-facing tools: the `web` internal toolset (`build_web_toolset`,
`primer/toolset/web/__init__.py`) exposes `web__web_search` (delegating to the
`WebSearchService`) and `web__http_request` (an `httpx.AsyncClient`-backed fetch
that returns `{status, headers, body, truncated}` with the body capped at 1 MB by
default).

The `system` toolset carries the active-config twins of the singleton routes
(`primer/toolset/_system_web.py`), all `required_role="admin"` like the routes:
`system__get_web_search_active_config` and `system__get_web_fetch_active_config`
return `{config, providers}`, the stored config plus the first 200 provider rows
by id as `{id, provider_type}` (the ids a set may name), or `type=unavailable`
when the singleton is missing. `system__set_web_search_active_config` and
`system__set_web_fetch_active_config` take `{config}` and answer the stored
`{config}`; an unknown id (the route's words) or an empty list (the argument
validation) is `type=validation-error` and stores nothing. A set is one row
write, so it stays interruptible. The four are ingested into `_internal_tools`
with the rest of the `system` toolset and are reachable over `POST /v1/mcp` once
exposed.

**Outbound request guard (SSRF).** `http_request`, the workspace-only
`download`, and the `local` web-fetch adapter build their default
`httpx.AsyncClient` with `guarded_async_client` from
`primer/common/netguard.py`. `http_request` and `download` do NOT follow
redirects (httpx's default `follow_redirects=False`; the 3xx comes back to the
agent, and `download` fails on it); only the local web-fetch adapter follows
them, and each hop to a new origin opens a new connection, which is checked
again. The httpcore network backend vets every new connection: it resolves the host to all its A/AAAA
records and refuses the request when ANY of them is not a public unicast
address (loopback, RFC1918, link-local including the cloud metadata address
169.254.169.254, CGNAT 100.64/10, ULA fc00::/7, fe80::/10, multicast,
unspecified, reserved, and the IPv4-mapped, NAT64 and 6to4 forms of those). It
then opens the socket to the vetted address itself, so a second DNS answer
cannot swap in an internal one (DNS rebinding); the Host header and the TLS
SNI and certificate check keep the original name. The connect timeout is one
budget for the whole connect: the resolution runs inside it, and the vetted
addresses are tried in order, each with an even share of the time left (no
racing), so a blackholed first address cannot use up the whole timeout. The
refusal is
`EgressRefused` (an `httpx.RequestError`), and the tool returns
`refused: <host> resolves to a private address (<ip>); an admin can allow it in
Settings, Web, Allowed internal addresses (or with system__set_egress_policy)`
as an `is_error` result. The module also carries an
aiohttp `GuardedResolver` and `vet_ip_literal` for the workspace `url` file
mounts, which are not switched over yet (they are guarded separately for now).

Two lists allow internal targets, unioned by the guard: the env baseline,
`AppConfig.egress_allow` (`PRIMER_EGRESS_ALLOW`, a JSON list of CIDRs, IPs or
exact host names, validated at boot, empty by default), which the lifespan
installs process-wide with `configure_egress_allow` because the guarded
clients are built inside factories that never see the config; and the stored
setting, an `EgressPolicy` row (`EGRESS_POLICY_ID = "_egress_policy"`,
`allow: list[str]`, `primer/model/egress.py`). The stored list is the half an
admin changes without a restart: `GET /v1/egress_policy` answers `{allow,
baseline}` (the stored list beside the env baseline, which is read-only on the
wire), and `PUT /v1/egress_policy` takes `{allow}` as a whole-list replace
(`[]` clears), stores it and applies it to its own process at once; every
process re-reads the row on a 5 s lifespan task, so a PUT applies in every
process within 5 s. Both routes are admin-only (403 `forbidden_role`), and the
PUT answers 422 `validation-error` naming the refused entry when the check
refuses one, storing nothing. The check (`check_allow_entries`,
`primer/common/egress_policy.py`) runs on the write path, on the row's own
validator, and at install: it refuses an entry that parses to nothing, and the
stored list alone sits under a floor the env baseline is not: an entry
covering the link-local / metadata range 169.254.0.0/16 (the IPv4-mapped
`::ffff:169.254.0.0/112` form included) or fe80::/10, or the host names
`metadata.google.internal` / `metadata` (a wider CIDR is refused whole);
loopback is not under the floor, so an admin may allow 127.0.0.1. A stored
list the check refuses at install is logged and the stored half stays empty
(baseline only): no crash, no partial apply. The same check and lists run
through the `system__get_egress_policy` / `system__set_egress_policy` tools
(`required_role="admin"`), and the console's web settings page ("Allowed
internal addresses") is the REST route's own UI. Because the client has an
explicit transport, httpx no longer reads `HTTP(S)_PROXY`
for these tools. The remote web-search and web-fetch providers (Jina,
Firecrawl, Exa, Tavily, DuckDuckGo) call fixed vendor endpoints configured by
an admin and fetch the user's URL from the vendor's network, so they are not
guarded. A client passed in explicitly (`build_web_toolset(http_client=...)`,
`LocalAdapter(client=...)`) is used as is; only tests do that.

Console: the search provider cards stay on Providers › Web Search, the
`web_search` class of the unified provider catalog
(`ui/components/provider-catalog.jsx`, reached at
`view=platform:providers:web_search`), with the shared form's Test affordance
and the catalog's delete action. The mode and the default or the ordered list,
for web search and for web fetch, and the fetchers themselves are set on
Platform › Web (`ui/components/web-settings.jsx`, `view=platform:web`,
admin only), which reads and writes the two singletons through
`GET` and `PUT /v1/web_search_active_config` and
`GET` and `PUT /v1/web_fetch_active_config`. Providers › Web Search draws no
active-config control of its own (plan 02 Task 22 removed the old
active-provider panel, `PC_ActiveWebSearchPanel`, that sat above the cards).
The page detail lives in the UI-pages docs.

Python: `WebSearchAdapter`, `SearchHit`, the named exceptions (re-exported from
`primer/web_search/__init__.py`), `WebSearchService`, and `WebSearchRegistry`.

## 9. Internal contracts

- **`WebSearchAdapter` ABC** (`primer/web_search/adapter.py`): abstract async
  `search(query, count, safe_search) -> list[SearchHit]` and a default no-op
  `aclose()`. Concretes raise `WebSearchUnavailable` for transient / quota errors
  and `WebSearchProviderError` for misconfiguration; any other exception class is
  treated as a programmer bug and propagates unchanged.
- **A keyed adapter never lets its API key into the text of a failure** (`primer/common/transport_text.py`; the Exa, Firecrawl and Tavily search adapters and the Exa, Firecrawl and Jina fetch adapters). A pasted API key often ends in a newline, h11 refuses it as a header value, and httpx raises `LocalProtocolError: Illegal header value b'<the key>\n'`. Used to be: the adapters put that text in `WebSearchUnavailable` / `WebFetchUnavailable`, the tools returned it to the AGENT (`web-search failed: ...`: the session transcript, the model vendor, every user of the session), the services and tools logged it, and the OpenTelemetry httpx client span recorded the raw exception (status description, `exception.message`, stack trace) when OTLP export is on. Two layers; for a padded key the key is out of every sink Primer controls:
  1. **A key h11 would reject is not sent.** `require_sendable_key(label, key, error)` runs before the request in the five header adapters (Exa and Firecrawl search and fetch, Jina fetch; Jina's key is optional, `None` passes): a key that differs from its `strip()`, is not ASCII or is not printable (a pasted `\n`, `\r\n`, `\t`, NUL, an NBSP, an accented letter) raises the provider error `<name> api_key has surrounding whitespace or a control/non-ASCII character; re-enter it`, with no part of the key in it. The check is a SUPERSET of what h11 rejects (it also refuses an interior tab, other control characters and DEL; no vendor key holds them), so a key it refuses is one nobody could use. No request is made, so **the OpenTelemetry client span never exists** (this is what closes that sink), the `httpcore` DEBUG line `send_request_headers.failed exception=LocalProtocolError(... b'<key>')` is never emitted and a non-ASCII key no longer ends in a `UnicodeEncodeError`. It is a `ProviderError` (misconfiguration), so aggregated mode falls back as it does for any misconfigured provider. Tavily sends its key in the JSON body, which h11 never reads, and is not refused.
  2. **Whatever text an adapter raises is masked with its own key.** `transport_failure(label, exc, config)` (the transport error), `unexpected_status(label, code, body, config)` (a vendor's non-2xx body) and `vendor_text(label, text, config)` (any other text a vendor sent: Firecrawl search's `error` on a 200 with `success: false`) run the text through `primer.llm._failure.scrubbed_event_text` with the adapter's own config, the rule the LLM adapters use: the configured `api_key` as itself, repr-escaped and whitespace-normalised, URL userinfo, `Bearer` and `Basic` tokens. The reason (`ReadError`, `unexpected status 400`) is kept and the key is not, in the tool result, in the aggregated `all N providers failed: ...` summary and in every log line. This covers a VALID key that a transport echoes (a proxy, a debugging layer) and a vendor's 4xx body that quotes the key. A vendor's text is scrubbed FIRST and cut to 200 characters AFTER, so a key straddling the cut is never left partly readable and a message is never longer than its label plus 200. The transport error is raised `from None`: the library's exception, whose text is the raw one, is not chained, so a traceback printed anywhere shows the masked text only; the exception type and the masked text carry the reason.
  The mask is at the source, not in the tools. A source test DISCOVERS the keyed adapters (the files under `primer/web_search` and `primer/web_fetch` that mention `api_key`), asserts they are the six it covers, and fails one that formats `{exc}` itself, chains the raw exception, or sends a header key without the check, so a seventh keyed adapter cannot be added silently. NOT covered, and not coverable in an adapter: a VALID key that a transport echoes reaches the OpenTelemetry client span (the raw exception) BEFORE the adapter masks anything, so the first layer closes the span only for a key h11 rejects; the LLM SDKs and the embedding, speech and MCP clients are separate. The general ticket (write-time key validation for every provider, and an OpenTelemetry span redactor) covers both.
- **Named-exception dispatch**: `WebSearchUnavailable` and `WebSearchProviderError`
  (both `PrimerError` subclasses) are the only signals the registry and service
  treat specially. The service skips on these (plus `NotFoundError` for a deleted
  row) in aggregated mode and propagates everything else.
- **`safe_search` handling differs per backend**: DuckDuckGo maps the full
  three-tier enum (`off`/`moderate` pass through, `strict` becomes DDG `on`);
  Tavily collapses lossily to a boolean (`off -> false`, `moderate`/`strict ->
  true`); Firecrawl and Exa have no `safe_search` and DEBUG-log the discarded
  value. The tool's three-tier enum stays uniform across backends because each
  collapse happens inside the adapter.
- **`SearchHit` wire contract**: every adapter normalises its engine's result keys
  into `SearchHit(title, url, snippet)` (DDG `href`/`body`, Tavily `content`,
  Firecrawl `description`, Exa `text`). No new fields may be added without bumping
  the `web__web_search` tool's wire schema.
- **Registry race contract**: `WebSearchRegistry.get` constructs outside the lock;
  concurrent gets for the same id may build twice but only one wins the cache and
  the loser is `aclose()`-ed (failure is logged, non-fatal).
- **Active-config cache contract**: `WebSearchService` caches the singleton for 5
  seconds; the PUT route calls the sync `invalidate_active_config()` on success.
  The TTL is the safety net for multi-process deployments where the in-process
  invalidate call does not reach every worker.
- **One check, two callers**: the PUT routes and the set tools run
  `unknown_provider_ids` and `save_active_config`
  (`primer/web_search/active_config.py`, `primer/web_fetch/active_config.py`), so
  a tool cannot store what the route refuses, and both refuse in the words of
  `unknown_ids_message`. The tools leave the cache to its 5 s TTL: the cache is
  local to one process and a tool may run in another (a worker), so a local drop
  would look like parity and do nothing where it matters. Their descriptions
  promise the change within 5 seconds, and
  `tests/toolset/test_system_web_active_config.py` ties that promise to the
  services' `cache_ttl_seconds` default.
- **Reserved ids**: `RESERVED_WEB_SEARCH_IDS = {'DuckDuckGo'}` and the singleton id
  `_active_web_search_config` gate the router create / delete paths and the
  bootstrap writes.
- **Toolset immutability**: `InternalToolsetProvider` takes a defensive copy of its
  registry (`dict(registry)`) at construction, so the `web` toolset cannot be
  mutated through the provider after build.

## 10. Testing patterns

- `tests/web_search/` holds the subsystem unit tests: `test_adapter.py`,
  `test_models.py`, `test_registry.py`, `test_service.py`, plus one adapter file
  per concrete (`test_duckduckgo_adapter.py`, `test_tavily_adapter.py`,
  `test_firecrawl_adapter.py`, `test_exa_adapter.py`). The DDG test patches
  `ddgs.DDGS`; the REST adapter tests assert the per-status error mapping
  (401/403, 402, 429, 5xx, transport, non-JSON), the `safe_search` collapse, and
  the result-key normalisation.
- `tests/toolset/test_web_tools_do_not_echo_the_provider_key.py`, `tests/toolset/test_web_unexpected_status_does_not_echo_the_provider_key.py` and `tests/api/test_web_provider_test_routes_do_not_echo_the_key.py` pin the item above, hermetically (`tests/web_loopback.py`: a loopback server that accepts and closes and counts its connections, one that answers a canned status; nothing leaves 127.0.0.1). Eight padded or non-ASCII keys are refused with the exact text and ZERO connections, through the adapters, the tools (single and aggregated mode, with every Primer log record, message and `extra`) and the draft `_test` routes; a plain key is still sent; an in-memory transport that echoes the request is masked with the adapter's own key (a key the generic `Bearer` rule cannot hide, and the exact echoed form); a vendor's 400 body, and Firecrawl search's `success: false` text, that quote the key across offset 200 leave no part of it and are still cut to 200 characters; and the source guard above (which discovers the keyed adapters, is itself pinned by a planted seventh module, and finds a `raise ... from exc` in the syntax tree). The `_test` route tests replace the adapter factory with a loopback adapter and count connections.
- `tests/api/test_web_search_providers.py` covers the CRUD + `_test` + `_types`
  surface: reserved-id rejection, mismatched `provider_type`/`config.type`
  rejection, registry invalidation on update / delete, cascade-block on delete of a
  referenced row, and the `SecretStr` redaction round-trip.
- `tests/api/test_web_search_active_config.py` covers the singleton GET / PUT:
  bootstrap-seeded value, `unknown_provider_ids` 422, aggregated dedup round-trip,
  empty `provider_ids` rejection, and `service.invalidate_active_config()` being
  called on a successful PUT.
- `tests/api/test_web_search_bootstrap.py` covers bootstrap idempotency: fresh
  storage gets the DDG row plus the single-mode singleton pointing at it,
  re-running does not error or overwrite, and the `web__web_search` wire shape is
  unchanged post-bootstrap.
- `tests/web_search/test_active_config.py` and
  `tests/web_fetch/test_active_config.py` cover the shared check and write on a
  real sqlite store: unknown ids in config order, the route's words, create when
  missing then replace, the routes calling these very functions, and a REST pin
  of the 422 `unknown_provider_ids` body and of the route's cache drop (after a
  write only).
- `tests/toolset/test_system_web_active_config.py` covers the four `system`
  tools through the real toolset: admin role, MCP-exposable, conforming
  descriptions that promise the 5 s TTL (pinned to `cache_ttl_seconds`), the
  get's `{config, providers}`, an ordered list stored without duplicates, an
  unknown id and an empty list refused with nothing stored, and
  `type=unavailable` with no singleton.
  `tests/e2e/test_web_active_config_tools_journey.py` has a scripted admin agent
  set an ordered fetch list and reads it back over REST.
- `tests/ui/test_web_settings_section.py`, `tests/ui/test_web_settings_page.py`
  and `tests/ui/test_web_settings_verb.py` cover the Platform › Web page in V8
  (`tests/ui/_web_settings_harness.py`: the real kit and foundation, refusals
  from the real router): the exact PUT bodies, the missing-id option, the
  last member that cannot be unticked, one PUT at a time, the fetcher cards,
  the Register overlay, the read-only rendering for a non-admin and the palette verb.
  `tests/ui_e2e/test_web_settings_journey.py` drives it in a browser.
- `tests/toolset/web/test_factory.py` and `tests/toolset/web/test_tools.py` cover
  the toolset: `list_tools` yielding exactly two ids, dispatch through a fake
  `WebSearchService`, the required `web_search_service` kwarg, the
  `WebSearchProviderError` vs `WebSearchUnavailable` envelope wording, the
  `http_request` round-trip and body truncation, and the zero-byte-cap rejection.

## 11. Historical decisions

- **The default web-search backend shipped as DuckDuckGo via the keyless `ddgs` package, with the sync call wrapped in `asyncio.to_thread`.** Why: Bing Web Search retired and Brave dropped its free tier in 2025, leaving DDG as the only no-key, pure-Python option that needs no headless browser. Spec: docs/superpowers/specs/2026-05-08-web-toolset-design.md.
- **The internal toolset was built by a factory rather than a config row, and `InternalToolsetProvider` took a defensive copy of its registry at construction.** Why: it removed the failure mode where deleting a config row would un-register the tools, making the `web` toolset immutable from the caller's perspective. Spec: docs/superpowers/specs/2026-05-08-web-toolset-design.md.
- **Tool-level failures returned `ToolCallResult(is_error=True)` while argument-validation failures raised `BadRequestError`.** Why: transient upstream errors should let the LLM react on the next turn rather than crash the executor, while programmer-visible misuse should bubble up through the registry. Spec: docs/superpowers/specs/2026-05-08-web-toolset-design.md.
- **The `http_request` response body was hard-capped at a default 1 MB with a boolean `truncated` field rather than an inline marker.** Why: tools driven by LLMs can be coaxed into pulling arbitrarily large bodies, so a fixed byte cap was the cheapest memory-safety defence. Spec: docs/superpowers/specs/2026-05-08-web-toolset-design.md.
- **No SSRF / private-IP guard was added for v1 (superseded, see the next entry).** Why: the framework targets trusted-agent contexts, so ringfencing was documented as deliberately out of scope for a follow-up. Spec: docs/superpowers/specs/2026-05-08-web-toolset-design.md.
- **An SSRF guard replaced the v1 "no guard" decision (security sweep 2026-10-08, SSRF-03).** Why: the web tools are `required_role="user"` and agent-callable, so a prompt-injected agent could read cloud metadata, the Kubernetes API, the Postgres host or localhost admin ports from the platform process. The guard checks at connect time in the network backend rather than with a pre-flight lookup, so redirects and DNS rebinding are covered by the same check; internal targets are an explicit operator opt-in (`egress_allow`).
- **The hard-coded DuckDuckGo backend was promoted into a `WebSearchAdapter` ABC with a per-row `WebSearchRegistry`, making web search a first-class peer of the LLM and embedder provider subsystems.** Why: the registry pattern composes uniformly across provider types, so the same per-row cache / invalidate / aclose discipline applies. Spec: docs/superpowers/specs/2026-06-03-web-search-providers-design.md.
- **Aggregated mode used failure-only fallback with explicit priority ordering rather than quota counters or load-balancing.** Why: the simplest correct model of "primary plus fallbacks" is to try the next provider when one errors, and explicit ordering is clearer for operators. Spec: docs/superpowers/specs/2026-06-03-web-search-providers-design.md.
- **The reserved DuckDuckGo provider row and the active-config singleton were auto-bootstrapped at lifespan in that order (DDG first, then the singleton referencing it).** Why: the singleton's reference validation runs at write time, and seeding both makes web search work zero-config and idempotent across restarts. Spec: docs/superpowers/specs/2026-06-03-web-search-providers-design.md.
- **The active-config singleton used a 5-second TTL on the service's read cache.** Why: it is the safety net for multi-process deployments where the PUT route's in-process `invalidate_active_config()` call does not reach every worker. Spec: docs/superpowers/specs/2026-06-03-web-search-providers-design.md.
- **The `web__web_search` tool's wire schema (id, description, args schema, result shape) was kept bit-identical through the provider-model migration.** Why: MCP clients already calling the tool keep working without modification while the dispatch internals moved behind the service. Spec: docs/superpowers/specs/2026-06-03-web-search-providers-design.md.
- **Two extra adapters (Firecrawl and Exa) shipped beyond the spec's Tavily-only roster, and the `WebSearchRegistry` factory parameter became optional defaulting to `default_web_search_factory`.** Why: the additional keyed backends rounded out the provider roster and the default factory removed boilerplate at every construction site. Spec: docs/superpowers/specs/2026-06-03-web-search-providers-design.md.
- **The active-config controls got a page of their own, Platform › Web, and the web fetch choice got its first console controls (platform revamp 2026-10-18).** Why: the user asked for one Web settings page, where an admin chooses which providers answer web searches and page fetches (one provider, or an ordered list tried in turn) and manages the fetchers, instead of a chip on the Providers page that covered web search only. Spec: docs/superpowers/specs/2026-10-18-platform-view-revamp-design.md, section 8.
