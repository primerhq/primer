# Model Providers

## 1. Purpose

This subsystem turns Primer's provider-neutral model interfaces into the wire formats of concrete vendors, for three
families: streaming LLMs (`primer/llm/`), text embedders (`primer/embedder/`) and cross-encoder rerankers
(`primer/cross_encoder/`). Callers depend only on the ABCs `LLM`, `Embedder` and `CrossEncoder` (`primer/int/`).
`ProviderRegistry` (`primer/api/registries/provider_registry.py`) builds and caches one adapter per provider row.

## 2. Conceptual model

- **Provider row** (`LLMProvider`, `EmbeddingProvider`, `CrossEncoderProvider`): the backend (`provider`), its
  connection `config` and its `limits`. Embedding and cross-encoder rows also list their `models`; an LLM row does not.
- **Model profile** (`ModelProfile`): what an LLM provider serves. A single profile is one `(provider, model)` pair
  with API-level settings; an aggregated profile is a failover chain of single ones. Agents name a profile, and a
  session may override it.
- **Adapter**: the live object built from a row, which translates `Message`, `Tool` and `StreamEvent`
  (`primer/model/chat.py`) and `EmbeddingPart` / `EmbedResponse` (`primer/model/embedding.py`). Vendor-specific knobs
  travel in `extended: dict`, and an adapter drops keys it does not know with a DEBUG line.

| Family | Backends |
|---|---|
| LLM | `openresponses`, `openchat`, `gemini`, `anthropic`, `ollama`, `openrouter`, and the agent runtimes `claude_code`, `codex`, `antigravity` |
| Embedder | `huggingface`, `openai`, `gemini` |
| Cross-encoder | `huggingface` |

## 3. Architecture patterns implemented

- **Thin ABC, fat adapter.** `LLM` declares `stream`, `count_tokens`, `count_tokens_detailed` (with a default) and
  `aclose`; it has no `list_models()`, because profiles are the registry of what an LLM provider serves.
- **Validate at construction, connect on first use.** `__init__` raises `ConfigError` when the row's type or config
  class is wrong; the SDK client or local model is built on first use.
- **One `RateLimiter`, never a local semaphore.** Keys `llm:{id}`, `embedder:{id}`, `cross_encoder:{id}`, limit
  `limits.max_concurrency`, so it holds across processes (`InMemoryRateLimiter` when none is injected).
- **One exception classifier per SDK** (`primer/common/{openai,anthropic,google}_errors.py`), shared by every adapter
  on that SDK.
- **OpenAI-family helpers** (`_openai_common.py` for sampling, `_openai_compat.py` for Chat Completions).
- **Retries wrap, they are not inside.** The registry wraps every LLM adapter except `aggregated` in `RetryingLLM`.
- **Observability.** Every `stream()` has an `llm.stream` span and the `llm_*` counters.

## 4. Code layout

| Path (under `primer/`) | Holds |
|---|---|
| `int/llm.py`, `int/embedder.py`, `int/cross_encoder.py`, `int/coordinator.py` | the ABCs, `RateLimiter` |
| `model/providers/` (re-exported by `model/provider.py`) | provider rows, enums, configs, `Limits` |
| `llm/<backend>.py`, `llm/aggregated.py`, `llm/retrying.py`, `llm/_retry.py` | adapters, failover, retries |
| `llm/_timeout.py` | stall timeouts and safe response close |
| `llm/_reasoning.py`, `llm/settings_catalogue.py` | reasoning mapping, allowed profile settings |
| `llm/_failure.py`, `common/error_codes.py` | failure messages and codes |
| `llm/counting.py`, `llm/_tokenizer/` | token counting |
| `llm/agent_runtime/`, `llm/claude_code/`, `llm/codex/`, `llm/antigravity/` | the CLI runtimes: child process, history replay, wire, translation, status, adapter |
| `model_profile/` | profile resolution (`resolver.py`), write checks, choices |
| `embedder/`, `cross_encoder/` | embedding and rerank adapters (`_prompts.py`: query and document prefixes) |
| `api/routers/providers.py`, `api/routers/hf_hub.py`, `common/hf_hub.py` | CRUD, discovery, draft tests, Hub check |
| `toolset/_system_probes.py` | the tools that probe a provider before it exists |

Console: `web/src/features/platform/intelligence/` (`ProvidersPage.tsx`, `ProviderForm.tsx`, `ProfilesPage.tsx`).

## 5. Data model

### Limits

| Field | Default | Bounds |
|---|---|---|
| `max_concurrency` | required | requests in flight per row |
| `request_timeout_seconds` | 300 | the gap between stream events (stall) |
| `connect_timeout_seconds` | none | opening the stream (for a runtime, spawn to first event); none never aborts a cold load |
| `total_timeout_seconds` | none | one whole generation |
| `max_retries` | 3 | quick retries of a failed call; 0 means none |
| `retry_delay_seconds` | 5 | the wait before each of them, between this and twice this |
| `retry_backoff_seconds` | 300 | the wait once they failed, before an agent's turn starts again |

A write needs at least one of `request_timeout_seconds` and `total_timeout_seconds`; reads stay tolerant of older
rows. `connection_attempts` (total attempts, at least 1) is accepted as an input alias for `max_retries + 1` and is
never stored. Reducing `max_concurrency` does not revoke calls already admitted, and waiters are served in arrival
order.

### Provider configs

`config` is a union whose class is chosen **by the `provider` value** (`_coerce_config_to_provider`), never by shape:
several configs look alike, and first-match validation would silently drop fields. `OpenRouterConfig` forbids extra
keys, has no `url` and requires `api_key`. Elsewhere `api_key` is optional, so a keyless or proxy-fronted server
works and a real provider answers 401 at call time. `HuggingFaceConfig.token` is optional.

`openresponses`, `openchat` and the `openai` embedder do not ask which server is behind the URL: every server that
speaks the format gets the same request, the key is optional, and a `flavor` in a stored row is ignored.

**Credentials in URLs and secrets** follow the masking rules in [rest-api](../architecture/rest-api.md): a served mask
is restored only for the origin it was stored for, and refused otherwise or on create. A Base URL may carry
`user:password@`, so LLM, embedding and speech `url` fields (and the MCP toolset URL, the OIDC discovery URL and
OpenRouter's `app_url`) are masked URL types (`primer/model/masked_url.py`); the stored row and the adapters keep the
real value. An OIDC `client_secret` sent blank or masked is kept only while the discovery URL's origin is unchanged.
Never dump a provider row with `serialize_as_any` (pydantic skips the masking then; a static test fails on
it), and fingerprint a row in its storage form.

The `claude_code`, `codex` and `antigravity` configs hold **no credential**: the CLI's own login on each worker host is
the credential. Their `pass_env` names extra worker variables to copy to the child; a name starting `PRIMER_` or
containing `KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `DATABASE` is refused.

### Aggregated model profiles

A profile with `kind: "aggregated"` names two or more single profiles in `members`; the order is the failover chain.
It has no provider, model or context length of its own: `resolve_model` (`model_profile/resolver.py`) reports the
smallest member window. Its routing fields:

- `strategy`: `sequential` (default, always start at the first) or `round_robin` (rotate per call, per process).
- `failover_point`: `before_first_token` (default) or `mid_stream` (opt-in; may repeat tokens already shown).
- `failover_on`: `transient` (rate limit, 5xx, timeout, network) or `transient_and_config` (default; also auth and bad
  request).

`model_profile/checks.py` (router and tools) refuses at write time: `aggregation_too_small`, `self_reference`,
`duplicate_member`, `member_not_found`, `nested_aggregation`, `provider_not_found`, and `profile_kind_immutable` (a
profile never changes kind, so a member cannot become an aggregate).

`AggregatedLLM` (`llm/aggregated.py`) resolves each member per call, so a member edit applies to the next call, and the
registry keeps one instance per profile (so round robin persists); editing or deleting the profile drops it.

- A member fails either by **raising** before the first event (classified by exception class) or by **yielding**
  `Error(fatal=True)`. **The window closes at the first event of any kind**, `StreamStart` included, except in
  `mid_stream` mode.
- Yielded errors often carry no code, so a code-less fatal error is eligible under either policy. That is safe because
  auth failures raise at connect.
- When all fail, the error is a `RateLimitError` listing each member's failure. Its code says whether waiting can help
  (`llm/failure_kind.py`, which the agent loop uses too): none when a member may come back, `llm_stream_error` when
  that is unclear, `pool_refused` when every member refused. But when every member failed because
  the prompt did not fit, the last member's `BadRequestError` is re-raised, so the agent's overflow recovery runs (it
  records the rejecting member's own window) ([agents](agents.md)).

### Model profiles

The `model_profiles` router and tools are admin-only. Any signed-in user may list
`GET /v1/model_profiles/choices` (or `system::list_model_profile_choices`): `{id, description, kind, context_length}`
for the profiles they may use, never the provider, model name, members or config (`model_profile/choices.py`). A
profile whose id is `choices` cannot be fetched by id.

A profile's `config` is `reasoning` (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, null for the vendor
default, or `{"custom": "<value>"}` sent verbatim) and `extended`. **Every model call made under a profile applies
it**: agent turns, subagents, graph agent nodes and both compaction summarisers (`profile_extended` then
`profile_stream`, `llm/_reasoning.py`). A call with no config sends no `extended`. On a key collision the `reasoning`
level wins on the leaf it sets, merged into `extended`. The approval judge names a provider and model, not a profile.

**Settings are validated at the write door.** `settings_catalogue.py` lists, per wire, the keys, types and bounds a
`config.extended` may hold; `check_profile_settings` refuses anything else (`invalid_model_setting` at
`config.extended.<path>`). A provider edit does not re-validate its profiles, and a key the wire no longer takes is
dropped at call time with one warning (never the value).

**A setting never fails a call.** When a stream is refused before its first event (a 400 or 422) and the message names a
setting that call sent, `profile_stream` retries once without the profile's settings. If that works, the adapter
instance calls that model without them for the rest of the process, warning once: a profile's reasoning stays off for
that model until the adapter is rebuilt (restart or provider edit). A refusal that names no setting, or one after the
first event, is never retried.

Reasoning is mapped per adapter and model (`llm/_reasoning.py`); where a model has no true off, the closest setting is
sent, and a model not in a table gets nothing (except OpenAI-style deployment names, which get `reasoning_effort`, and
self-hosted template switches). Open-weight families whose template names its own levels (`_TEMPLATE_FAMILIES`: Qwen4
takes low, high and xhigh; Qwen3.8 low, medium and xhigh; K2 Horizon low, medium and high, and cannot be turned off)
get the nearest level they take, a tie going to the higher:

| Wire | Level maps to |
|---|---|
| `anthropic` | `thinking` budget (4.5 and earlier), adaptive thinking plus `output_config.effort` (later); off depends on the model |
| `gemini` | a `thinking_budget` (2.5) or a `thinking_level` clamped to the model's levels (3 and later) |
| `openresponses`, `openchat` | `reasoning.effort` / top-level `reasoning_effort`, by the model's name, within the family's range (a template family: its own level, and `none` for off where it has one); non-reasoning models get nothing |
| `ollama`, `openrouter` | `think`, `reasoning.effort` |
| `claude_code`, `codex`, `antigravity` | the CLI's effort flag, clamped to what it takes |

On `openresponses` and `openchat`, a model no table knows gets `none` for off, `high` for xhigh and max, and otherwise the level's own name
(vLLM turns the template's thinking off for `none` and on for anything else). On `openchat`, a level sent this way replaces
`enable_thinking` and `reasoning_effort` in the profile's own `chat_template_kwargs`, because two answers are refused.
vLLM's Responses endpoint ignores the level: use `openchat` to control reasoning there.

Request shaping beyond the profile:

- A knob the OpenAI SDK does not know travels in `extra_body`. A forced `tool_choice` is sent as the caller chose it.
- **OpenAI reasoning models** (known by name, on `openchat` and `openresponses`) get
  `max_completion_tokens` on Chat Completions and lose `temperature` and `top_p`, unless the effort is `none` on a model
  that has a true `none` (gpt-5.1 to 5.x); primer does not rely on a default it did not send
  (`fit_openai_reasoning_request`).
- **Anthropic** (`_fit_thinking`, `_fit_sampling`): a forced tool runs without thinking; a manual budget is lowered to
  fit `max_tokens` or thinking is dropped, also on a call that continues a tool round; while thinking, sampling knobs
  that break it are dropped; newer models that take no sampling knobs lose them always. Sampling knobs the SDK omits go
  in `extra_body`.
- An aggregated call applies each member's own config; the aggregate carries none.

### Tokenizer vocabularies

The OpenAI-family counter needs two tiktoken vocabularies. **The counter never fetches them**: it reads the cache
directory, verifies sha256 against `llm/_tokenizer/vocab_pins.py`, and raises `TokenCounterUnavailable` when anything
is missing. The Docker image bakes them (the `tokenizer-vocab` stage runs `scripts/bake_tokenizers.py`, checked again
with `--check`); a pip install does not have them. A test fails when a tiktoken bump moves a vocabulary.

### Token counting

Nothing on a live turn path counts yet: compaction still uses a character estimate.

- **Counters raise, they do not estimate.** `count_tokens_detailed` returns a `TokenCount` (`exact` only for the model's
  own tokenizer or a vendor endpoint; media are a flat estimate) or raises `TokenCounterUnavailable` or a provider
  error. `count_prompt_tokens` (`llm/counting.py`) never raises: it falls back to a labelled estimate, negative-caches
  transient failures per `(provider, model)` for 60 s, and never caches a deterministic rejection.
- Synchronous counters run on a two-thread executor. An aggregated profile counts with the first member that can and
  never claims exactness.
- Anthropic and Gemini count with the vendor endpoint, bounded to 3 s for the whole call; Gemini sends contents only
  and estimates system text, tools and media. Ollama counts with a cached local tokenizer and is never exact.

### What `Usage.input_tokens` means

It is **the whole prompt processed, cached tokens included**, and `cached_input_tokens` is a subset of it
(`tests/llm/test_usage_semantics.py`). Anthropic's adapter adds cache reads and creation back; OpenAI-compatible
servers and Ollama are mapped but not verified, and Ollama may report a truncated prompt. A cost computed from
`input_tokens` alone over-charges cached traffic.

## 6. Lifecycle

The registry builds an adapter on first lookup, caches it by row id and calls `aclose()` when the row is invalidated.
A stream validates the model, translates, takes the limiter slot, calls the SDK and classifies. Embedders reject an
unsupported part **before** taking a slot; local models run in `asyncio.to_thread`.

- **Exactly one terminal event:** `Done`, or `Error(fatal=True)` for a failure after the stream opened. A failure before
  it opened raises the classified error, and a stall or total timeout raises `ProviderTimeoutError`.
- **Retries** (`RetryingLLM`, `llm/_retry.py`): only `NetworkError`, `ProviderTimeoutError`, `ServerError` and
  `RateLimitError`, never an explicit rejection (bad request, auth, unknown model, unsupported content), and **never
  after the first event**. Each wait is the retry delay to twice that, or the provider's `retry-after`, up to the
  longer of twice the delay and 10 s (`longest_quick_wait`). The
  final error says "(after N attempts)". The agent loop goes on from there (see agents.md, "A failed model call"), so
  these are the quick first attempts of a turn. Embedders, TTS and ASR run their own loop with
  SDK retries off and release the slot before waiting. `aggregated` is not wrapped: it fails over instead.
- **Stream close.** Anthropic and OpenChat own the SDK response until iteration ends and close it, with its timeout
  iterator, on every exit (end, error, consumer close, cancellation) before releasing the slot. A guard in
  `_timeout.py` makes concurrent closes join one task, so a cancellation does not cut the transport close short. It
  relies on the SDKs' response object, so SDK upgrades need the offline transport tests.

## 7. Persistence

Rows are ordinary CRUD entities. The first boot seeds the reserved `huggingface` embedder (empty token, so public
models load with no setup) and `huggingface-ce` reranker; LLM providers are always operator-made. Token-count caches
are in memory only.

A saved-row probe stamps only `last_probe_at`, `last_probe_ok` and `last_error`, with a field-scoped write guarded on
the provider kind and URL, so an edit saved during the probe is kept.

## 8. Public surfaces

- **Models:** `GET /v1/llm_providers/{id}/models` lists the registered profiles;
  `GET /v1/llm_providers/{id}/discovered_models` (saved row, secrets read server-side) and
  `POST /v1/llm_providers/_discover_models` (draft) ask the upstream. `system::fetch_llm_provider_models` calls the
  same function. Ollama reads each model's window from `/api/show`, OpenRouter from its catalogue; a model whose window
  is unknown is listed without one.
- **Embedding discovery:** `POST /v1/embedding_providers/_discover_models` works for `openai` (all `/models`) and
  `gemini` (`embedContent` models), the two `_types` marks `discoverable`; `huggingface` has no inventory.
- **Draft tests:** `POST /v1/embedding_providers/_test` and `POST /v1/cross_encoder_providers/_test` (admin), and the
  matching `system` tools, take a row with every key optional, store nothing and always answer 200 with
  `{"ok": ...}`. A Hugging Face draft runs the Hub check on its models (1 to 50). An edit must not send a saved row's
  masked draft: it would authenticate with the mask.
- **Probe errors are masked**: the configured key, URL credentials and Bearer tokens are removed, and a validation
  failure never prints the typed value (`draft_error`, `_reraise_masked`).

### Hugging Face model check

`POST /v1/huggingface/_check_models` (admin, and the `check_huggingface_models` tool) says, before a provider is
registered, whether each model exists and the token may pull it: `{"models": [...], "token": ...}`, 1 to 50 names,
nothing stored. `check_hf_models` (`common/hf_hub.py`) answers per name `ok`, `gated`, `disabled`, `bad_token`,
`not_found`, `invalid_name` or `error`, and never raises.

- The endpoint is `HF_ENDPOINT` (never taken from a request, which would send the token anywhere), and a redirect to
  another origin drops the `Authorization` header.
- A name must match `HF_REPO_ID_RE` before it reaches the URL. The token is only a header: never in a URL or a message.
- A check without a token asks anonymously, although the loading library also falls back to `HF_TOKEN`.

### Agent runtimes (`claude_code`, `codex`, `antigravity`)

A worker drives the operator's locally installed, logged-in CLI (`claude`, `codex`, `agy`).

- **One fresh process per model step** (`max_concurrency` bounds them), in a private temporary directory and its own
  process group, with a parent-death signal on Linux; a crash sweep removes leftovers, and on macOS a child of a killed worker may run until
  then.
- **The child gets a minimal environment** plus `pass_env`, never the worker's own. Codex and antigravity copy only the
  login and settings files they need (regular files only) into an isolated home, and copy a refreshed login back only
  when it changed and is valid. On Linux antigravity also gets the D-Bus variables to reach the keyring. The CLI's
  slash commands are off, so a user message is not run as a command.
- **Primer executes every tool.** The CLI's built-in tools are off, its own tool calls are refused or never answered,
  and the step ends with `tool_use`, so approval gates apply. Claude Code and antigravity reach primer's tools through
  a loopback MCP bridge with a random per-step path (`claude_code/bridge.py`).
- Older history is sent as text (claude_code, antigravity) or injected items (codex); only the latest tool round is
  replayed as structure.
- Status and discovery run on the host that serves the request: the CLI must be installed, logged in and at least
  2.1.322 (claude), 0.171.0 (codex) or 1.5.0 (agy). `GET /v1/llm_providers/{provider_id}/runtime_status` (admin)
  returns `{host, installed, version, logged_in, meets_minimum}`. Account details the CLI prints are reduced to a
  boolean or model names and never leave the probe. Claude's model list is the CLI's answer to an `initialize`
  control request (no model call), run in an empty folder; the moving `default` pick is left out.
- `temperature`, `top_p`, `stop` and `max_output_tokens` are ignored; `tool_choice` `none` exposes no tools;
  `response_format` uses the CLI's schema option; `count_tokens` raises.
- Errors: a missing binary is `ConfigError` naming the host; not logged in is `AuthenticationError`; a plan limit is
  `RateLimitError` (so an aggregate fails over); too long a prompt is `BadRequestError` (so compaction reacts). A
  failure before any event is raised, so retries and compaction see it. A Claude Code step whose tool bridge did not
  connect fails as transient rather than run without tools.

## 9. Internal contracts

- **Stop reasons** map to one set. A natural stop with tool calls is `tool_use`; a truncated `length` stays
  `max_tokens`; unknown is `other`; `raw_reason` keeps the server's string. `tool_turn_cap` comes only from the agent
  loop.
- **Tool-call ids:** adapters without them (Gemini, Ollama) synthesise `call_{index}`.
- **Chat Completions calls are tracked by stream index**, and a new id on a live index starts a new call (some gateways
  number every parallel call alike).
- **OpenResponses** sends `store=False`, keeps system messages as input items, ignores `stop`, and replays text-only
  assistant turns as string content (strict servers reject the list form). Its `error` event is `Error(fatal=False)`,
  followed by `response.failed`, which is `Error(fatal=True)`: a `Done` would let half a reply pass for a whole one.
- **Refusals** reach the consumer as `ExtendedEvent(RefusalDelta)`.
- **Anthropic** has no JSON mode: `response_format` becomes a `structured_output` tool, offered beside real tools with
  `tool_choice` auto or forced when there are none, and its output streams as text. Another `tool_choice` with it is a
  `ConfigError`. With no cap set, `max_tokens` is the model's own maximum, asked once from the Models API (64,000 if it
  does not say).
- **Unsupported parts raise** `UnsupportedContentError`; nothing is silently dropped.
- **Gemini** clients are pinned to `v1beta` (`GEMINI_BASE_URL`): the SDK's default `v1` does not serve the `-latest`
  and preview models.
- **The HuggingFace embedder L2-normalises** every vector (the stores rank by cosine) and adds the model family's
  query and document prefixes. The OpenAI embedder forwards `dimensions` unchecked.
- **In-process models keep `transformers`' own layers.** By default it swaps them for compiled kernels downloaded from the
  model hub; `primer/__init__.py` sets `USE_HUB_KERNELS=NO` unless the operator set it.
- **Failure messages** name the configured provider id and kind and carry the provider's own words, capped (300
  characters, 4000 for a message kept as is), normalised and credential-masked **before** the cap
  (`describe_failure`, `scrubbed_event_text`). Masking is best effort: it covers the configured key and URL password,
  Basic and Bearer tokens and URL credentials. Errors the overflow detection reads keep the SDK's message.
- **A provider's error code** survives only when it matches `[A-Za-z0-9_.:-]{1,64}`, else it is `provider_error`
  (`safe_code`, enforced in `PrimerError` and the `Error` event). Not null: a code-less failure rests a session, while
  an unclassified code ends it.

### Writes that run code on the host

Creating or changing a `stdio` toolset is admin-only, on REST and the system tools (`toolset_admin_reason`,
`toolset/toolset_checks.py`); a call with no known role is refused, so an MCP client cannot use the generic tools for
it. Every signed-in user writes a python toolset that the host confines
([python-runner-toolset](python-runner-toolset.md) says what stays with an admin). A `stdio` command must also pass `mcp_stdio_allowed_commands`. On an OAuth MCP toolset, changing the URL or the OAuth block is admin-only too and deletes the shared sign-in.
Deleting is user-tier. An operator may also switch on the seeded approval policy for these writes
([bootstrap-primer](bootstrap-primer.md)).

### Use grants

Profiles and the providers are grantable infrastructure: admins create and edit them, and grants only say who may use
them ([access control](../architecture/access-control.md)). Rows the platform writes are public; new ones private.
`resolve_llm(person=)` checks the profile **and every LLM provider it resolves to** (a grant on an aggregate covers its
members, not the reverse). A refusal (`model_profile_unusable`) fails the turn and pauses the session, which resumes
after a grant; agent and graph saves refuse a profile the saver may not use as `model_profile_not_found`.

## 10. Testing patterns

Adapter suites are under `tests/llm/` and `tests/embedder/` with mocked SDK clients; a static test fails a local
semaphore. Each runtime has a fake CLI (`tests/llm/claude_code/fake_claude.py`, `codex/fake_codex.py`,
`antigravity/fake_agy.py`) chosen through `binary_path`, and a real-CLI smoke test that only runs when its
`PRIMER_TEST_*` variable is set, because it spends the operator's plan. Live smokes under `tests/integration/` need the
vendor's key and skip without it.

## 11. Historical decisions

- **A shared limiter, not a semaphore**, because two processes would double the load on a provider.
- **One provider type per wire format, not per server**: one request suits every server that speaks the format, and what
  a request needs beyond that follows from the model's name.
- **OpenRouter is its own type**, because it needs its own shape, factory, discovery and form.
- **Pre-stream errors raise, mid-stream errors are events**, so a consumer's `async for` always ends cleanly.
- **A fresh CLI process per step** rather than one warm process per conversation: about 200 MB each would exhaust a
  worker serving many sessions and graph nodes.
- **Ollama ignores `tool_choice`** rather than raising, so callers need no special case.
