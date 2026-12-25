# Web search

## 1. Purpose

Agents search the web, read pages and make HTTP requests through the built-in `web` toolset. This page covers that
toolset, the search and fetch providers an admin registers behind it, the setting that names which provider answers,
and the guard that keeps these tools away from internal addresses.

## 2. Conceptual model

- A **provider row** (`WebSearchProvider`, `WebFetchProvider`) names one backend and its config. Search has DuckDuckGo
  (no key), Tavily, Firecrawl and Exa. Fetch has `local` (primer fetches the page itself), Jina, Firecrawl and Exa.
- The **active config** is one row per kind. It names one provider (`single`) or an ordered list (`aggregated`), where
  the next provider is tried when one fails. One choice answers every agent of the deployment.
- A **service** reads the active config, a **registry** turns a row id into a live **adapter**, and the adapter talks to
  the vendor.

```mermaid
flowchart LR
    Tool["web__web_search / web__web_fetch"] --> Service["service"]
    Service --> Active["active config row, cached 5 s"]
    Service --> Registry["registry, one adapter per row"]
    Registry --> Adapter["adapter"]
    Adapter --> Vendor["vendor or page"]
```

## 3. Architecture patterns implemented

- [Provider pattern](../architecture/provider-pattern.md): config union, registry and factory. The factory imports an
  adapter only when a row needs it.
- [Auto-bootstrap](../architecture/auto-bootstrap.md): a fresh install can search and fetch without any setup.
- [REST conventions](../architecture/rest-api.md): `make_crud_router` for the rows, a GET and PUT pair for each active
  config.
- [Storage](../architecture/storage.md): rows are plain `Storage[T]` rows.
- [Secrets](secrets.md): an API key may hold `${secret:NAME}`; it is resolved when the adapter is built.

## 4. Code layout

| Path | What it holds |
|------|---------------|
| `primer/model/web_search.py`, `primer/model/web_fetch.py` | rows, config unions, reserved ids, active configs |
| `primer/web_search/`, `primer/web_fetch/` | `adapter.py` (the ABC, results, errors), one file per backend, `service.py`, `active_config.py` |
| `primer/api/registries/web_search_registry.py`, `web_fetch_registry.py` | registries and default factories |
| `primer/api/routers/web_search.py`, `web_fetch.py`, `egress.py` | the routes |
| `primer/toolset/web/` | the four tools and `build_web_toolset` |
| `primer/toolset/_system_web.py`, `_system_egress.py` | the admin tools for the active configs and the allowlist |
| `primer/common/netguard.py`, `egress_policy.py` | the outbound guard and the check of its allowlist |
| `primer/common/bounded_read.py` | `read_capped`, the bounded body reader |
| `primer/common/transport_text.py` | keeps API keys out of error text |
| `primer/api/_app_bootstrap.py`, `_app_lifespan.py` | the seeding and the wiring |
| `web/src/features/platform/connections/WebSettingsPage.tsx` | the console page Platform, Web |

## 5. Data model

- `WebSearchProvider`: `id`, `provider_type`, `config`. `provider_type` repeats `config.type` so rows can be queried by
  it; a row where the two differ is refused. API keys are `SecretStr`, so every answer masks them.
- `ActiveWebSearchConfig`, id `_active_web_search_config`: `{mode: single, provider_id}` or
  `{mode: aggregated, provider_ids}`. The list must not be empty; a repeated id is kept once, in order.
- `SearchHit`: `title`, `url`, `snippet`. This is exactly what the tool returns, so a new field changes the tool's
  contract.
- `FetchedPage` (`primer/web_fetch/adapter.py`): the page as markdown, plus `final_url`, `status`, `content_type` and
  `is_thin` (under 200 characters came out, the page probably needs JavaScript).
- Reserved rows: `DuckDuckGo` for search, `local` for fetch.
- `EgressPolicy`, id `_egress_policy`: `allow`, the internal targets an admin has opened.

## 6. Lifecycle

**Start.** `_bootstrap_web_search` creates the `DuckDuckGo` row first and the active config second, because the config
names the row. It changes nothing that exists, and two processes may run it at once. Then the registry, the service and
the toolset are built and put on `app.state`.

**A search.** The tool checks its arguments and calls the service. In single mode errors go straight to the caller. In
aggregated mode the service walks the list and moves on when a provider is gone (`NotFoundError`), misconfigured
(`WebSearchProviderError`) or down (`WebSearchUnavailable`). When all fail, the answer is one `WebSearchUnavailable`
that lists each reason. Any other exception is a bug and is not swallowed.

**A fetch** works the same way, with one addition: a thin page also moves on to the next provider. The last thin page is
returned when nobody did better. The text is cut at `max_chars` / `max_lines`, or at 100 KiB when neither is given.

**A change of the active config** reaches every process within 5 seconds, the services' cache time. The PUT route also
drops its own process's cache. The system tools do not, because a tool may run in another process; their description
promises the 5 seconds.

**A change of a provider row** evicts its adapter in every process over the invalidation bus. An evicted adapter is
closed only after its running calls are done, and an adapter built from a row that was read before the eviction is never
cached.

## 7. Persistence

The provider rows, the two active configs and the egress policy are storage rows. Nothing else is stored: adapters and
the 5 second cache live in memory, and no search result is kept.

## 8. Public surfaces

**Tools for agents** (`primer/toolset/web/tools.py`):

| Tool | Does | Limits |
|------|------|--------|
| `web__web_search` | a ranked list of hits | `count` 1 to 25, default 5 |
| `web__web_fetch` | a page as markdown | 100 KiB of text by default; the `local` fetcher reads at most 5 MiB |
| `web__http_request` | one HTTP request, returns status, headers, body, `truncated` | body 1 MB, `timeout_seconds` up to 300, default 30 |
| `web__download` | a file into the workspace | 100 MB and 300 s in total |

`download` exists only with a workspace and is never offered over MCP. Its `max_bytes` argument only lowers the cap, and
a file over the cap is refused with nothing written. The caps are arguments of `build_web_toolset`; no setting changes
them.

**Routes** (under `/v1`; the fetch side has the same set with `web_fetch`):

| Route | Notes |
|-------|-------|
| `/web_search_providers` | CRUD. Creating the reserved id is a 409, deleting it a 403, deleting a row the active config names a 409 `cascade_blocked` |
| `POST /web_search_providers/_test` | one search with an unsaved draft; answers `{ok, hits}` or `{ok: false, error}`, credentials masked |
| `GET /web_search_providers/_types` | the config fields per type, for the form |
| `GET`, `PUT /web_search_active_config` | GET is a 503 `subsystem_not_bootstrapped` when the row is missing; PUT is a 422 `unknown_provider_ids` when an id has no row |
| `GET`, `PUT /egress_policy` | admin only; `{allow, baseline}`, PUT replaces the whole `allow` list |

Reads of the providers and the active config are open to every full user; writes, `_test` and `find` need an admin.

**Tools for admins**: `system__get_web_search_active_config`, `system__set_web_search_active_config`, the same pair for
`web_fetch`, and `system__get_egress_policy` / `system__set_egress_policy`. A get of an active config also returns the
first 200 provider rows, which are the ids a set may name.

**Console**: Platform, Providers registers and tests the search and fetch providers. Platform, Web holds the two active
configs and the allowed internal addresses.

## 9. Internal contracts

**Adapters**
- `WebSearchUnavailable` means try again or try the next one (429, 5xx, network). `WebSearchProviderError` means an
  admin has to fix something. These two are the only exceptions an adapter may raise on purpose.
- The tool turns both into an error result the model can react to. Wrong arguments are a `BadRequestError`.
- `safe_search` has three levels for the agent. DuckDuckGo supports all three, Tavily only on and off (`moderate` and
  `strict` are both on), Firecrawl and Exa ignore it and log that at DEBUG.
- The route and the tool that set an active config share one check and one write (`active_config.py`), so a tool cannot
  store what the route refuses.

**API keys stay out of error text and logs** (`primer/common/transport_text.py`)
- A key that cannot be sent as a header (spaces around it, control or non-ASCII characters) is refused before the
  request, with a text that quotes no part of it.
- Every text an adapter raises, from the network library or from the vendor, goes through `transport_failure`,
  `unexpected_status` or `vendor_text`. These mask first and cut to 200 characters after, so a cut cannot leave half a
  key. Raise the result `from None`, so the original text is not chained to it.
- A test finds every adapter with an `api_key` and fails one that skips these helpers.

**Bodies are read up to a cap** (`read_capped`)
- The cap counts decoded bytes and bounds every decode step, so a small compressed reply cannot grow in memory. Only
  plain, gzip and deflate are read. Data after the end of the compressed stream, or a stream that ends early, is an
  error, never a short result.
- The deadline is for the whole call, body included, through `asyncio.timeout`. The HTTP library's own timeouts are per
  operation and do not stop a slow drip.
- Replies of remote providers are read through `send_capped`, at most 8 MiB. A cut JSON reply counts as unavailable;
  Jina's markdown is kept with a note.
- A redirect target the HTTP library cannot parse raises `httpx.InvalidURL` or a `UnicodeError`, which are not
  `HTTPError`. Catch them too, or the whole turn fails.

**Outbound guard** (`primer/common/netguard.py`)
- `http_request`, `download` and the `local` fetcher use `guarded_async_client`. Every new connection resolves the host,
  is refused when any of its addresses is not public, and then connects to the address that was checked. This holds for
  every redirect and every retry, so no check before the request is needed.
- `http_request` and `download` do not follow redirects. The `local` fetcher follows at most 10, one guarded request
  each.
- Internal targets open through two lists that are added together: `PRIMER_EGRESS_ALLOW` (a JSON list of networks,
  addresses or exact host names, checked at start) and the stored `EgressPolicy`, which an admin changes while the
  server runs. Every process reads the stored list again every 5 seconds.
- The stored list cannot open link-local addresses or cloud metadata hosts. Loopback may be opened. A stored list that
  fails the check is logged and ignored as a whole.
- These clients ignore `HTTP_PROXY` and `HTTPS_PROXY`.
- Calls to the remote providers are not guarded: an admin configured them, and the vendor fetches the page from its own
  network.

**Toolset**: `InternalToolsetProvider` copies its registry when it is built, so the `web` toolset cannot be changed or
deleted at run time.

## 10. Testing patterns

- `tests/web_search/` and `tests/web_fetch/` hold one file per adapter plus the models, registry and service. The
  adapters run on faked transports; nothing reaches the network.
- `tests/web_loopback.py` is a server on 127.0.0.1 that counts its connections. Use it to show that a request was not
  sent.
- `tests/toolset/web/` covers the tools and the guard, `tests/api/test_web_search_*.py` the routes and the seeding,
  `tests/toolset/test_system_web_active_config.py` the admin tools.

## 11. Historical decisions

- DuckDuckGo is the default because it needs no key.
- Aggregated mode is a fixed order with fallback on failure, not load balancing or quotas: it is easy to predict.
- The guard checks at connect time and not before the request, so redirects and changing DNS answers need no rule of
  their own.
- The `web` toolset is built from code and not from a row, so nobody can delete it by accident.
