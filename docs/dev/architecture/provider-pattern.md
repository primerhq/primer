# Provider Pattern

## 1. Purpose

The provider pattern is how Primer talks to every external model family and tool source through a single, uniform shape. Each family is defined by an abstract base class (ABC) under `primer/int/`; each concrete integration is an *adapter* that subclasses the ABC and translates the universal interface onto one vendor SDK or wire protocol. A persisted `*Provider` row (Pydantic, discriminated by a provider-type enum) configures each adapter, and a per-row registry constructs, caches, and invalidates adapter instances on demand.

The same shape recurs across six independent families:

- LLMs (`primer.int.LLM`, adapters under `primer/llm/`).
- Embedders (`primer.int.Embedder`, adapters under `primer/embedder/`).
- Cross-encoder rerankers (`primer.int.CrossEncoder`, adapters under `primer/cross_encoder/`).
- Toolset providers (`primer.int.ToolsetProvider`, adapters under `primer/toolset/`).
- Vector stores / semantic-search providers (`VectorStoreProvider`, adapters under `primer/vector/`).
- Web-search backends (`primer.web_search.WebSearchAdapter`, adapters under `primer/web_search/`).
- Channel adapters (`primer.channel.adapter.ChannelAdapter`, adapters under `primer/channel/`).

This document describes the cross-cutting pattern that all of these share: the ABC surface, how to add a new implementation, the lifecycle contract (`aclose`), how concurrency is mediated through the Coordinator's `RateLimiter`, how configs are disambiguated, and how the registries wire adapters to their REST consumers. Per-family detail (per-event mapping tables, OAuth, the Lance catalogue, the web-search fallback chain) lives in the subsystem docs and the originating specs; this doc is the shared spine.

## 2. Visual overview

Each family is one ABC plus N adapters constructed from a discriminated config. The class diagram below shows the seven ABCs that follow the pattern and their current concrete implementations.

```mermaid
classDiagram
    class LLM {
        <<abstract>>
        +list_models() Iterable~str~
        +stream(...) AsyncIterator~StreamEvent~
        +count_tokens(...) int
        +aclose() None
    }
    class Embedder {
        <<abstract>>
        +list_models() Iterable~str~
        +embed(...) EmbedResponse
        +aclose() None
    }
    class CrossEncoder {
        <<abstract>>
        +list_models() Iterable~str~
        +score(...) list~float~
        +aclose() None
    }
    class ToolsetProvider {
        <<abstract>>
        +list_tools(...) AsyncIterator~Tool~
        +call(...) ToolCallResult
        +is_yielding(name) bool
        +requires_session(name) bool
        +aclose() None
    }
    class VectorStoreProvider {
        <<abstract>>
        +initialize() None
        +get_vector_store() VectorStore
        +aclose() None
    }
    class WebSearchAdapter {
        <<abstract>>
        +search(...) list~SearchHit~
        +aclose() None
    }
    class ChannelAdapter {
        <<abstract>>
        +initialize() None
        +verify() None
        +post_prompt(env) dict
        +aclose() None
    }

    LLM <|-- OpenResponsesLLM
    LLM <|-- OpenChatLLM
    LLM <|-- OpenRouterLLM
    LLM <|-- AnthropicLLM
    LLM <|-- GeminiLLM
    LLM <|-- OllamaLLM
    Embedder <|-- OpenAIEmbedder
    Embedder <|-- GeminiEmbedder
    Embedder <|-- HuggingFaceEmbedder
    CrossEncoder <|-- HuggingFaceCrossEncoder
    ToolsetProvider <|-- InternalToolsetProvider
    ToolsetProvider <|-- McpToolsetProvider
    VectorStoreProvider <|-- PgVectorStoreProvider
    VectorStoreProvider <|-- PgVectorScaleStoreProvider
    VectorStoreProvider <|-- LanceVectorStoreProvider
    WebSearchAdapter <|-- DuckDuckGoAdapter
    WebSearchAdapter <|-- TavilyAdapter
    WebSearchAdapter <|-- FirecrawlAdapter
    WebSearchAdapter <|-- ExaAdapter
    ChannelAdapter <|-- SlackChannelAdapter
    ChannelAdapter <|-- TelegramChannelAdapter
    ChannelAdapter <|-- DiscordChannelAdapter
```

## 3. Public surface

The ABCs live under `primer/int/` (plus `primer/web_search/adapter.py` and `primer/channel/adapter.py`). They share four conventions:

- **Bind at construction, select per call.** An adapter is bound to exactly one configured provider at `__init__` and may serve several models; the `model` argument on each method picks which one. `LLM.stream`, `Embedder.embed`, and `CrossEncoder.score` all take `model` per call and validate it against the declared list.
- **One typed result, one typed error vocabulary.** Methods return a Pydantic / dataclass result (`StreamEvent`, `EmbedResponse`, `ToolCallResult`, `SearchHit`, `PromptEnvelope`) and raise subclasses of `primer.model.except_.PrimerError`. Adapters wrap vendor SDK exceptions into `PrimerError` subclasses at the SDK boundary; see section 5.
- **`list_models()` is declarative.** For LLM / Embedder / CrossEncoder it returns the names from `provider.models`; no adapter queries upstream for its model list.
- **`aclose()` is a default-no-op lifecycle hook.** Defined on every ABC; idempotent; adapters that hold an HTTP pool, websocket, or subprocess override it. The registries call it on invalidation and shutdown.

Key abstract methods by family:

- `LLM` (`primer/int/llm.py`): `list_models`, `stream` (an async generator yielding `StreamEvent`; always emits exactly one terminal event, `Done` on success or `Error(fatal=True)` on failure), `count_tokens` (a hot-path best-effort token estimate used by compaction), and `aclose`.
- `Embedder` (`primer/int/embedder.py`): `list_models`, `embed` (one vector per input in input order; rejects unsupported `EmbeddingPart` types with a typed error rather than dropping them), and `aclose`.
- `CrossEncoder` (`primer/int/cross_encoder.py`): `list_models`, `score` (one relevance score per document, in input order; empty input means no model call), and `aclose`.
- `ToolsetProvider` (`primer/int/toolset.py`): `list_tools` (async generator of `Tool` descriptors), `call` (returns `ToolCallResult`), plus two non-abstract hooks `is_yielding` and `requires_session` the MCP server endpoint uses to filter exposable tools, and `aclose`. Both abstract methods accept an optional `principal: str | None`; `call` also accepts an optional `ctx: ToolContext`. It also declares the class attribute `lists_remotely` (`False` by default, `True` on `McpToolsetProvider` alone): a provider whose listing goes over a network or starts a process says so, and a turn then lists its tools bounded (`primer/agent/tool_listing.py`) and leaves the toolset out of the turn, with a notice to the model, when it cannot list them, where a failure to list in-process still fails the turn.
- `WebSearchAdapter` (`primer/web_search/adapter.py`): `search` (returns `list[SearchHit]`) and `aclose`. The two named exceptions `WebSearchUnavailable` (transient / quota; logged at INFO) and `WebSearchProviderError` (misconfiguration; logged at WARN) are the only signals the registry and service treat specially; any other exception class propagates so programmer bugs are not swallowed.
- `ChannelAdapter` (`primer/channel/adapter.py`): `initialize`, `verify` (credential smoke test), `post_prompt` (renders and posts a `PromptEnvelope`), and `aclose`. All four are abstract here because a channel adapter always holds a live connection.
- `VectorStoreProvider` (`primer/int/vector_store_provider.py`): `initialize`, `get_vector_store`, `aclose`; constructed by `VectorStoreProviderFactory.create` in `primer/vector/factory.py`.

The `extended: dict[str, Any]` escape hatch on `LLM.stream` (and `ExtendedEmbeddingConfig` on `Embedder.embed`) carries provider-specific knobs that do not map cleanly across vendors (`seed`, `top_k`, `reasoning_effort`, `thinking_budget`, ...). Adapters silently ignore unknown keys.

## 4. How to add a new implementation

The steps are the same across families. Using an LLM adapter as the worked example:

1. **Add the provider-type enum value and config class** in `primer/model/provider.py`. Add a member to the relevant `*ProviderType` enum (e.g. `LLMProviderType.OPENROUTER`) and a Pydantic `*Config` class carrying the adapter-init-only fields (credentials, base URL). Put the field on the config, not the adapter constructor. Secrets are `SecretStr` so list / get responses redact them while the storage round-trip preserves plaintext.
2. **Disambiguate the discriminated config union.** If the new config shares a shape with a sibling (the OpenResponses / OpenChat overlap is the canonical case), the `LLMProvider._coerce_config_to_provider` `model_validator` (and `EmbeddingProvider`'s, which exists so a bad `openai` url is refused instead of validating as a Gemini config) pre-parses the config dict against the concrete class matching `provider` before validating, so union parsing cannot coerce the wrong arm (pydantic's smart mode keeps the member that sets the most fields, and a tie goes to the first). A validator added after rows exist needs a data migration for the rows the old union let through (see [storage](storage.md#data-migrations)). If a config has no distinguishing field at all (the OpenRouter case, where the only required field is `api_key`), set `model_config = ConfigDict(extra="forbid")` so a mis-shaped dict is rejected up front rather than silently coerced. These two mechanisms are the same union-disambiguation problem at two layers.
3. **Write the adapter** under `primer/llm/` subclassing `LLM`. The constructor takes the provider config plus keyword-only `rate_limiter` and `trace_llm_io`. It validates that `provider.provider` matches the adapter type and that `provider.config` is the matching subclass (raising `ConfigError` on a mismatch), stores the provider, and lazily constructs the SDK client on first use via a private `_get_client()`. Hold `self._rate_limit_key = f"llm:{provider.id}"` and `self._max_concurrency = provider.limits.max_concurrency`; wrap the in-flight critical section in `async with await self._rate_limiter.acquire(key, max_concurrency=...)`. When no `rate_limiter` is injected, fall back to `InMemoryRateLimiter` so unit-test construction stays dependency-free. Implement `aclose()` to close the SDK client idempotently.
4. **Translate at the boundary and classify exceptions.** Convert universal `Message` / `Tool` / `response_format` / sampling params to the SDK wire format, reject unsupported `Part` types with `UnsupportedContentError` before opening the stream, then call the matching shared classifier (`primer/common/<sdk>_errors.py`) on every SDK exception so vendor errors become `PrimerError` subclasses. Pre-stream failures raise; mid-stream failures yield a terminal `Error(fatal=True)` and return.
5. **Register the factory branch** in `primer/api/registries/provider_registry.py` (a new `case` in `_build_default_llm_factory`). Web-search and vector-store factories follow the same lazy-import branch shape in their own factory functions.
6. **Add tests.** A `tests/llm/<provider>.py` unit suite driving mocked SDK clients, an entry in `tests/llm/test_adapters_no_local_semaphore.py` coverage (it pins that no adapter holds a local `asyncio.Semaphore`), and a gated `tests/integration/test_<provider>_smoke.py` behind the relevant API-key env var. Per the project memory, smoke-test the change with `uv run primer api` and never inline secrets in tests.

Embedder, CrossEncoder, ToolsetProvider, WebSearchAdapter, and VectorStoreProvider follow the identical recipe in their own packages; the only differences are the abstract method set and which factory function gains the new branch.

Serve the class's form metadata. Every provider class with a console form exposes
`GET /v1/{plural}/_types`, returning one entry per provider-type value with
`{label, config_fields, row_fields, discoverable}` (plus `limits: true` when
the class carries a limits block). Mount that helpers router BEFORE the CRUD
router, or the literal `_types` path loses to `/{id}`. In the console, providers
are displayed on one kit page (`ui/components/provider-catalog.jsx`) with a fold per type
(`PK_Fold`), cards carrying reachability status and key facts (`PK_CardGrid`, `PK_Card`),
paged filtering (`PK_usePagedFilter`), and a unified register overlay
(`ui/components/providers/register-overlay.jsx`). Schema-driven provider types
render into the register overlay through the shared form (`ui/components/provider-form.jsx`);
it carries no field table of its own, so a new provider type becomes usable in the UI
the moment its enum and its `_types` entry land together.
The classes that serve it are llm, embedding, cross_encoder, stt, tts, web_search, web_fetch, object_store and
ssp (`ssp/_types`); `channel_providers` and `workspace_providers` have panels of their own and serve none. The
object-store entry (`primer/api/routers/object_store.py`, `object_store_helpers_router`, mounted before
the CRUD router) lists `db`, `filesystem` and `s3`, and its labels say what is true: every kind is built (`build_object_store`;
`s3` needs the `s3` extra, and without it the build is refused naming the extra), so no label says "not implemented". A kind the factory had
no builder for would have to say "not implemented yet: stored, never used" in its label.
Which store is used is not the row's choice: every consumer goes through the routing store (`ObjectStoreRegistry.get_default()`), which writes to the
ACTIVE provider (the reserved `artifact-storage-default` database until another is selected with `PUT /v1/object_store_active_config`), so a `db` or
`filesystem` row registered from the menu is not used until it is selected. The `filesystem` label and its `root` help say that the root is one folder that
every server pod mounts at the same path; the `s3` help says how the prefix is used, when an endpoint is needed, and that the two keys go
together (both, or neither for the server's own credentials). `tests/api/test_object_store_types.py` holds the
served fields to the config models in `primer/model/providers/object_store.py`, builds a row of each kind through the
factory to keep the labels true, and builds a row from what the form is told to ask for.

A provider whose backend needs its location made ready before it is used prepares it in the shared pre-write check, LAST, so a write another
check refuses prepares nothing. The `filesystem` object store is the one case: `prepare_object_store_provider` (`primer/object_store/checks.py`)
creates a NEW root and writes its `.primer-artifact-root` marker on a create and on an edit that changes the root (an edit that keeps it only
checks it), through the REST route and the system tools alike, and
answers 422 `object_store_root_unusable` naming `config.root` when it cannot. Building a backend does no IO: `initialize` checks the location in
the process that uses it (see [object-store](../subsystems/object-store.md)).

A cached live instance is built from the row as it was read, so a backend whose row names a LOCATION says whether it still serves a row:
`ObjectStore.serves(row)` (`primer/int/object_store.py`, default True). The routing store asks it at the re-read after a put writes
its location record; a store that no longer serves the row (the location moved while the put was in flight) has its bytes and record
removed and the put answers 409. The filesystem store compares the row's kind and `root` as the `Path` it writes under; the S3 store compares
its kind, `bucket`, `prefix`, `endpoint_url` and `region` with the values it was built from (the four that say where its objects are; new
keys or another addressing style reach the same objects).

A backend that holds a client is closed by the registry that cached it, and never under a call in flight. The object-store registry
counts LEASES: every `ObjectStoreRegistry.get_provider` takes one on the store it returns, and the caller returns it with
`release_provider` when its call is over (the routing store holds it for the whole put, get or delete, the clean-up after a failed put
included; the boot check returns it after the check). An eviction (an edit of the row) or a flush (a bus reconnect) closes an idle store at
once and RETIRES a leased one, which is closed when its last lease returns; a store built while an eviction raced its build is retired from
birth. The registry's `aclose` closes every cached and retired store. So an edit never fails a read or a write in flight, and a put whose row
moved meanwhile can still remove its object.

An optional backend imports its SDK only where it opens the client (`primer/object_store/s3.py` imports aiobotocore in `initialize`), its
builder calls `require_extra` first, and the module joins the import-linter "core layers" forbidden list, so a core install imports the app
and builds the row's object without the extra.

Serve a draft test where a draft can be tested. A class whose provider can be exercised before it is saved exposes
`POST /v1/{plural}/_test`, taking the draft row with every key optional and answering HTTP 200 with `{ok: true, ...}` or
`{ok: false, error}` (a draft that cannot be a row is `invalid draft: ...`, and the configured secrets are masked out of an
upstream failure). Mount it with the `_types` router, BEFORE the CRUD router, or the literal path falls through to `/{id}` and
answers 405. The classes that serve one are embedding and cross_encoder (`primer/api/routers/providers.py`: the models an
openai or gemini server lists, or the Hub check of a Hugging Face one; see `docs/dev/subsystems/model-providers.md`), stt and
tts (`speech.py`), web_search and web_fetch, and ssp (`ssp/_test`). The LLM class has no `_test`: its draft is probed by
`POST /v1/llm_providers/_discover_models`. object_store serves one too (`POST /v1/object_store_providers/_test`, a live
round trip that first prepares a new filesystem root, as the save would), and the console offers its Test button on it;
`channel_providers` and `workspace_providers` serve none. The
console offers a Test button only on a class that serves one, so a Test that answers 405 is never on screen.

## 5. Existing implementations

LLM adapters (`primer/llm/`, re-exported from `primer.llm`):

- `OpenResponsesLLM` (`openresponses.py`) talks the OpenAI Responses API; `count_tokens` uses tiktoken via `primer/llm/_tokenizer/openai.py`.
- `OpenChatLLM` (`openchat.py`) covers the generic legacy `/v1/chat/completions` surface that OpenAI-compatible third parties (LM Studio, vLLM, Ollama shim, Together, Fireworks) actually support; one request format for all of them.
- `OpenRouterLLM` (`openrouter.py`) is a thin OpenRouter specialisation adding `HTTP-Referer` / `X-Title` attribution headers. Importable but not in `__all__`.
- `AnthropicLLM` (`anthropic.py`) wraps `AsyncAnthropic`.
- `GeminiLLM` (`gemini.py`) and `OllamaLLM` (`ollama.py`).
- The `aggregated` LLM provider is a config-only variant: it holds no
  connection config of its own and instead wraps peer providers by id,
  resolving them lazily through the registry at call time.

The three OpenAI-family adapters share `primer/llm/_openai_common.py` (sampling-param builder) and `primer/llm/_openai_compat.py` (Chat Completions streaming compat). `count_tokens` is backed by per-provider tokenizers under `primer/llm/_tokenizer/` (anthropic, gemini, hf, openai, char_fallback); `_trace.py` holds the `trace_llm_io` debug-dump helper.

Embedder adapters (`primer/embedder/`): `OpenAIEmbedder` (OpenAI and any server with the same API), `GeminiEmbedder`, `HuggingFaceEmbedder`. A per-embedder task-prefix table lives at `primer/embedder/_prompts.py`.

Cross-encoder adapters (`primer/cross_encoder/`): `HuggingFaceCrossEncoder`, a third model family that landed after the shared-architecture spec and is held to the same no-local-semaphore invariant.

Toolset providers (`primer/toolset/`): `InternalToolsetProvider` (over a static registry; introspects each handler for `ctx` injection, and reads each tool's explicit `yields` / `requires_session` flags (declared at the `make_tool` call site) to answer `is_yielding` / `requires_session`) and `McpToolsetProvider` (per-dispatch stdio subprocess + `ClientSession`, started and closed around each dispatch via `_open_session`; fresh `streamablehttp_client` per HTTP call, a shared `ToolsetOAuthService` preflight and `McpBearerAuth` for OAuth-protected HTTP transports, `allowed_stdio_commands` allowlist enforcement, and the MCP 2025-11-25 tools/tasks extension). The MCP OAuth subsystem lives under `primer/toolset/oauth/`; see [mcp-oauth](../subsystems/mcp-oauth.md).

Vector-store providers (`primer/vector/`): `PgVectorStoreProvider`, `PgVectorScaleStoreProvider`, `LanceVectorStoreProvider`. Constructed via `VectorStoreProviderFactory.create`.

Web-search adapters (`primer/web_search/`): `DuckDuckGoAdapter` (full safe-search vocabulary), `TavilyAdapter` (boolean safe-search collapse), `FirecrawlAdapter` and `ExaAdapter` (no safe-search support). See `docs/dev/subsystems/web-search.md`.

Channel adapters (`primer/channel/{slack,telegram,discord}/`): functional Slack, Telegram, and Discord adapters plus `NullChannelAdapter` for tests. See `docs/dev/subsystems/channels.md`.

## 6. Wiring

Adapters never construct themselves on the consumer path. A per-row registry sits between the persisted provider rows and the consumers (REST routers, the agent loop, the worker pool). Three registries follow the pattern:

- `ProviderRegistry` (`primer/api/registries/provider_registry.py`) caches LLM / Embedder / CrossEncoder / Toolset adapters keyed by row id. A cache hit takes no lock; a miss holds a lock for its own id only across the storage read and the build, so a slow read never stalls another lookup and two misses on one id build once (GX-7). Every eviction and flush bumps a generation counter, and a build that saw it move serves its caller without being cached. Default factories dispatch on the provider-type enum.
- `SemanticSearchRegistry` and `WebSearchRegistry` each cache one provider instance per row id, running the storage lookup and factory call outside the lock so concurrent gets for different ids do not serialise; on a same-id race the loser is `aclose()`'d. The web-fetch and speech registries do the same, and all four keep the generation guard: an eviction during a build keeps that instance out of the cache (GX-4).

The registry contract is uniform: lazy `get_*` constructs on miss and caches; `invalidate_*` drops the cached entry at once, so new requests build a fresh adapter, and RETIRES the old one (`primer/api/registries/retirement.py`): its coroutine and async-generator methods are counted in place when it is built (a plain method that returns an iterator is invisible to the counter and would be closed under its own calls, so `RetryingLLM.stream` is an async generator), and it is closed only when none of its calls is running and it has been idle for `retire_idle_seconds` (30 s), so an edit or the Invalidate button no longer cuts a reply that is streaming from it (GX-1); a call that goes SILENT is the exception -- the adapter is closed anyway after `close_bound_seconds` (15 min) without any activity (an entry, an exit or a streamed item, so a long generation that keeps producing output is never cut) and the stuck call is logged, so a leaked stream cannot hold a retired client forever; `aclose()` closes every cached and every retired adapter at once. The semantic-search, web-search, web-fetch, speech (TTS and STT) and workspace-provider registries share `ProviderRegistry`'s bus wiring (`primer/api/registries/_invalidation.py`): once the lifespan has bound the coordinator's invalidation bus, `invalidate(id)` publishes on the registry's topic (`semantic_search_provider`, `web_search_provider`, `web_fetch_provider`, `text_to_speech_provider`, `speech_to_text_provider`, `workspace_provider`) and every process, the publisher included, evicts its own copy, so a key rotated in the API reaches the worker that runs the turns (GX-3); unbound, `invalidate` evicts locally, and a bus reconnect flushes the cache (the workspace-provider registry keeps a backend whose row has not changed, which it checks at the next use: the bus loses its connection with the database, and closing a backend cuts the turns that run in its workspaces). There are more than two indirections between an adapter and its consumer (lifespan to registry to bus to factory to adapter), so the sequence below shows the full wiring for the `ProviderRegistry` case.

```mermaid
sequenceDiagram
    participant Lifespan as app.py lifespan
    participant Coord as Coordinator
    participant Reg as ProviderRegistry
    participant Bus as InvalidationBus
    participant Factory as default factory
    participant Adapter as LLM adapter
    participant Router as REST router

    Lifespan->>Coord: CoordinatorFactory.create()
    Lifespan->>Reg: ProviderRegistry(storage_provider, ...)
    Lifespan->>Reg: bind_rate_limiter(coord.rate_limiter)
    Note over Reg: rebuilds default factories with shared RateLimiter
    Lifespan->>Reg: bind_invalidation_bus(coord.invalidation_bus)
    Reg->>Bus: subscribe(LLM_PROVIDER/EMBEDDING/CROSS_ENCODER/TOOLSET)
    Router->>Reg: get_llm(provider_id)
    alt cache miss
        Reg->>Factory: factory(row)
        Factory->>Adapter: AnthropicLLM(row, rate_limiter=...)
        Reg-->>Router: adapter (cached)
    else cache hit
        Reg-->>Router: cached adapter
    end
    Router->>Reg: invalidate_llm(provider_id) on PUT/DELETE
    Reg->>Bus: publish(LLM_PROVIDER, provider_id)
    Bus-->>Reg: _invalidate_llm_local on every subscriber
    Reg->>Adapter: aclose()
```

Two wiring seams are worth calling out. First, **concurrency is global, not per-process.** Every LLM / embedder / cross-encoder adapter takes a `rate_limiter: RateLimiter` constructor kwarg and routes each in-flight request through `async with await self._rate_limiter.acquire(key, max_concurrency=...)` keyed on `f"llm:{provider.id}"` (or `embed:` / `cross_encoder:`). `ProviderRegistry.bind_rate_limiter` threads the Coordinator's shared `RateLimiter` into the factories so per-provider budgets hold across processes; `AnthropicLLM` is the representative shape. `tests/llm/test_adapters_no_local_semaphore.py` is the active source-level pin that no adapter reintroduces a local `asyncio.Semaphore`. Second, **invalidation routes through the bus when bound:** `invalidate_*` publishes on the matching `InvalidationTopic` so every API and worker process evicts its local cache; when no bus is bound (single-process tests) it evicts locally.

## 7. Testing patterns

- **Unit tests drive mocked SDK clients.** `tests/llm/<provider>.py` and `tests/embedder/<provider>.py` inject `AsyncMock` SDK clients (`AsyncOpenAI`, `AsyncAnthropic`, google-genai, httpx) so the translation and exception-classification logic is exercised without network. The same shape covers `tests/toolset/`, `tests/channel/`, `tests/web_search/`, and `tests/vector/`.
- **The no-local-semaphore pin.** `tests/llm/test_adapters_no_local_semaphore.py` is a source-level assertion that every LLM, embedder, and cross-encoder adapter routes concurrency through the injected `RateLimiter` and holds no `asyncio.Semaphore`; it is the durable record that the original per-adapter-semaphore design was superseded.
- **Exception classifiers are tested in one place.** Because the classifiers are shared (`primer/common/<sdk>_errors.py`), the mapping rules are pinned once in `tests/test_openai_errors.py`, `tests/test_anthropic_errors.py`, `tests/test_google_errors.py`, etc., instead of per adapter.
- **Config disambiguation is tested at the model layer.** `tests/model/` covers the discriminated-union validators (the channel before-hook, the LLM `_coerce_config_to_provider` validator, OpenRouter's `extra="forbid"`).
- **Registry behaviour is tested directly.** `tests/api/test_provider_registry.py` and `test_provider_registry_invalidation.py`, plus `tests/api/test_channel_registry.py` and the web-search / semantic-search registry suites, cover the get / invalidate / aclose triad and the same-id race.
- **Integration smoke tests are gated.** `tests/integration/test_<provider>_smoke.py` runs only when the relevant API-key env var is set or a TCP probe succeeds (LM Studio at `PRIMER_E2E_LMSTUDIO_URL`, default `http://localhost:8080`); keys and the host are read from the environment, never inlined.
- **Optional dependencies surface at the right place.** Backend-specific tests use `pytest.importorskip` (e.g. `tests/vector/test_lance.py` skips when `lancedb` is absent) and adapter factories use lazy imports so unused vendor SDKs stay out of the import graph.
- **Distributed-mode scenarios.** `tests/distributed/scenarios/test_invalidation_bus.py` and `test_rate_limit.py` verify cross-process cache eviction and the global concurrency cap across two API processes.
- **Coverage gate.** `pyproject.toml` carries `pytest-cov` with `[tool.coverage.report] fail_under = 90`.

## 8. Historical decisions

- **Adapter concurrency moved from a per-adapter `asyncio.Semaphore` to a shared `RateLimiter` ABC keyed by `llm:{provider.id}`.** Why: a local semaphore only caps in-flight requests inside one process, so two API or worker processes against the same provider would double the upstream load; `tests/llm/test_adapters_no_local_semaphore.py` pins the post-spec design. Spec: docs/superpowers/specs/2026-05-27-coordinator-design.md.
- **Exception classification was hoisted into per-SDK shared classifiers in `primer/common/<sdk>_errors.py` instead of inline per adapter.** Why: every adapter wrapping the same SDK needs identical mapping rules, so centralising them made the rules testable in one place and removed drift. Spec: docs/superpowers/specs/2026-04-26-provider-adapters-shared-arch-design.md.
- **The root exception was named `PrimerError` and the module `except_.py`.** Why: `except` is a Python keyword so a module named `except.py` cannot be imported, and the importable namespace settled on `primer` rather than `matrix`. Spec: docs/superpowers/specs/2026-04-26-provider-adapters-shared-arch-design.md.
- **`OpenChatLLM` and `OpenRouterLLM` were added as separate adapters alongside the four spec adapters.** Why: the legacy `/v1/chat/completions` surface is what every OpenAI-compatible third party actually supports, and one wire for all of them avoids a provider type per server. Spec: docs/superpowers/specs/2026-04-26-provider-adapters-shared-arch-design.md.
- **`count_tokens(model, messages, tools)` became a mandatory abstract method on `LLM`, backed by per-provider tokenizers under `primer/llm/_tokenizer/`.** Why: `primer.agent.compaction_mixin.should_compact` needs a fast best-effort token count on the hot path, which is far too expensive to get through the streaming surface. Spec: docs/superpowers/specs/2026-04-26-provider-adapters-shared-arch-design.md.
- **`aclose()` was added as a lifecycle hook on every provider ABC.** Why: the registries cache adapter instances per row id and must drop and rebuild them when the underlying row is invalidated, and without `aclose()` the cached adapter's httpx pool would leak on every invalidation. Spec: docs/superpowers/specs/2026-05-08-rest-api-foundation-design.md.
- **`OpenRouterConfig` uses `ConfigDict(extra="forbid")` while sibling configs do not.** Why: OpenRouter's only required field is `api_key` with no url to tell it apart, so the discriminated union could not tell an OpenRouter-shaped dict from a mis-shaped sibling by field presence alone. Spec: docs/superpowers/specs/2026-04-26-provider-adapters-shared-arch-design.md.
- **`LLMProvider` gained a `_coerce_config_to_provider` model_validator that pre-parses config against the concrete class matching `provider`.** Why: `OpenResponsesConfig` and `OpenChatConfig` share a shape (`url` and `api_key`), so default first-match-wins union behaviour would silently coerce an openchat config into `OpenResponsesConfig`. Spec: docs/superpowers/specs/2026-04-26-provider-adapters-shared-arch-design.md.
- **Vector-store and web-search registries are per-row caches rather than a single-active registry.** Why: operators run multiple backends side by side (lance and pgvector per collection; a DuckDuckGo plus a fallback chain), so a single-active row did not match how providers are actually managed. Spec: docs/superpowers/specs/2026-05-08-rest-api-foundation-design.md.
- **MCP OAuth uses one persisted, admin-owned sign-in per toolset.** Why: every API and worker process must send the same operator-selected upstream identity, refresh it safely across pods, and recover after a restart. Browser authorization and client credentials both terminate in the shared `ToolsetOAuthService`; callers read status instead of selecting a principal-specific token. Spec: docs/superpowers/plans/2026-10-18-platform-revamp-07-mcp-oauth.md.
- **The old in-memory, per-user OAuth handoff was retired.** It raised `AuthRequiredError(auth_url, state)` and expected a caller to feed a code back into `complete_oauth`, but it was never wired end to end and could not share state across processes. The shared sign-in replaces that past design. Spec: docs/superpowers/specs/2026-04-26-toolset-provider-oauth-design.md.
- **Web-search promotion to a `WebSearchAdapter` ABC made the previous structural-protocol backend a first-class provider peer of `primer.llm` and `primer.embedder`.** Why: it lets the per-row registry pattern compose uniformly, so web search gets its own registry, reserved-id bootstrap, and console page like every other provider family. Spec: docs/superpowers/specs/2026-06-03-web-search-providers-design.md.
- **The channels core kept its own `ChannelAdapter` ABC with an import-time factory registry rather than folding into the provider registry.** Why: each per-platform package self-registers on import so the core can land independently of any one platform, and `build_adapter` fails loudly with `ConfigError` at CRUD time when a row names an uninstalled provider. Spec: docs/superpowers/specs/2026-05-24-channels-core-design.md.
- **`LanceVectorStoreProvider` shares only `VectorStoreProvider` / `VectorStore` with the pgvector backends, with no intermediate base.** Why: sharing more would couple Postgres lifecycle (psycopg pools, schema search_path) to the embedded backend; the single ABC kept downstream consumers unchanged. Spec: docs/superpowers/specs/2026-05-25-lance-ssp-design.md.
