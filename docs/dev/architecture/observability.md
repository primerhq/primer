# Observability

## 1. Purpose

Telemetry that shows what a running `primer` process is doing: OTEL traces (exported over OTLP), Prometheus metrics that are scraped from `GET /metrics`, JSON logs carrying the active trace and span ids, and per-session and per-graph-node turn logs. `ObservabilityConfig` (`primer/api/config.py`) gates the first three. When off there is no tracer provider and no `/metrics` route (404), and the default turn-log writer does nothing.

OTLP carries traces only. Metrics reach a collector by scrape.

## 2. Visual overview

```mermaid
flowchart LR
    CFG[ObservabilityConfig] --> T[tracing.setup]
    CFG --> M["/metrics mount"]
    CFG --> L[log correlation]
    SITES[LLM adapters, tools, claims, turns] --> T
    SITES --> REG[metrics.registry]
    REG --> M
    DISPATCH[session dispatch, graph executors] --> W[TurnLogWriter]
    W --> JSONL[turns.jsonl]
    W --> ROWS[TurnLogRecord rows]
```

The plumbing lives in `primer/observability/`; call sites live in the subsystems they measure.

## 3. Public surface

| Piece | What it does |
|---|---|
| `tracing.setup(config)`, `get_tracer(name)` | Tracer provider, OTLP exporter (gRPC) when `otlp_endpoint` is set, FastAPI, asyncpg and httpx auto-instrumentors, each in its own `try`. No-op when disabled. Unit tests get the OTEL no-op tracer |
| `tracing.span(tracer, name)` | The way to open a span (section 4) |
| `metrics.registry` | A dedicated `CollectorRegistry` (not the global one). Import the module, not the names: `reset_for_test()` rebinds them |
| `metrics.ALLOWED_LABEL_NAMES` | The label allowlist (below) |
| `logging_integration.install_log_correlation()` | Adds `otelTraceID` and `otelSpanID` to records inside a span. Auto log export stays off, because it would ship raw exception data past the masking filter |
| `log_buffer`, `span_buffer` | In-memory rings (5,000 records, 2,000 spans, `config.self_repair`) the [self-repair](../subsystems/self-repair.md) tools read; dropped at exit |
| `turn_log_writer`, `session/timeline.py`, `worker/identity.py` | Turn logs, the derived turn tree, the stable worker label |

**Label cardinality is guarded.** Every label name on every instrument must be in `ALLOWED_LABEL_NAMES`, and `session_id` is not: a per-session label grows the series count without bound, so per-session detail comes from the timeline, not from a metric. The `worker` label is `stable_worker_label` (`primer/worker/identity.py`: hostname plus worker index); lease ownership keeps a per-start id.

### Credential masking

Spans and logs are masked on their way out, but the masking **recognises shapes only**: a secret with no recognisable shape, such as a bare key in prose, is not masked. Keep credentials out of URLs and span attributes where the upstream allows it (Gemini model discovery sends its key in a header), and never print a value a person typed.

- **Spans:** `RedactingSpanExporter` (`span_redaction.py`) wraps the OTLP exporter and the ring buffer, so every finished span crosses it once, auto-instrumented ones included. It masks URL credentials, Bearer and Basic tokens, known credential query parameters, webhook and bot path tokens, and every captured header outside a short safe list. A value it fails on is replaced; a span it cannot handle is dropped alone.
- **Logs:** `_UrlSecretFilter` is put on the root handler and the `uvicorn.access` and `uvicorn.error` loggers by `configure_logging`, which both entry points call before serving. It covers the message, args, string extras and exception text, and `_JsonFormatter` masks the finished line again. It never raises into the logging call.
- **Turn errors:** `to_problem_details(exc)` builds the envelope every session reader sees. It carries the exception class and an `error_id`, **never a traceback**, and redacts `detail`. The same id is logged once: an expected failure class as a WARNING, anything else at ERROR with the traceback. `record_without_traceback` strips tracebacks from older stored rows.

FastAPI server spans are not created today: `tracing.setup` runs after the app is built, and the instrumentor only patches apps built later.

## 4. How to add a new implementation

**A metric:** declare it in `metrics.py` bound to `registry`, add it to `__all__`, mirror it in `reset_for_test()`, and write it from a call site. Use bounded labels only. Do not gate the call site on the config.

**A span:** get a tracer once per module and use `with _tracing.span(_tracer, "<name>"):`. Do **not** call `record_exception` or `start_as_current_span` where a tool's or provider's exception can leave the block: the SDK exports the raw message and a stacktrace ending in it. `tracing.span` records the type and masked message, sets ERROR, ignores cancellation and re-raises. Use it only in a `with`, not as a decorator on `async def`. A test scans `primer/` for spans opened the SDK's way (the two `claim.due` spans are exempt).

**A turn-log writer:** subclass `TurnLogWriter` (`append` returns a rising `seq`, `aclose` is idempotent), wire it through `SessionDispatchDeps.turn_log_writer_factory` or the graph executor's factory, and append with `safe_append` so an I/O failure never aborts the run. A new I/O seam goes on `WorkspaceIO` (`append_state_line` is the example).

## 5. Existing implementations

### Spans

| Span | Where |
|---|---|
| `llm.stream` (provider, model, max tokens, usage, and the messages only with `trace_llm_io`) | every LLM adapter |
| `tool.exec` (`tool.name`; `tool.via='mcp'` from the MCP endpoint) | `ToolExecutionManager.execute`, `invoke_one` |
| `claim.due` | both claim engines |

### Metrics

| Family | Meaning and labels |
|---|---|
| `llm_tokens_total`, `llm_duration_seconds`, `llm_failure_total`, `llm_retry_total` | Per provider |
| `llm_calls_total{provider_id,profile_id,status}`, `llm_profile_tokens_total{profile_id,direction}` | One per model call, written at the agent loop's single seam (`_observe_llm_call`). `status` is `ok`, `error`, `interrupted` |
| `llm_prompt_estimate_ratio{provider_id}` | Reported input tokens over our character estimate of the prompt sent (below) |
| `llm_count_tokens_total{provider_id,source,outcome}`, `llm_count_tokens_seconds`, `llm_tokenizer_ready{name}` | `count_prompt_tokens` (`primer/llm/counting.py`). Alert on `outcome="fallback_bug"` |
| `tool_calls_total{name,outcome}`, `tool_duration_seconds{name}` | `name` is the routed id or `unknown`, cut at 128 characters, so invented names add one series |
| `claim_queue_depth`, `claim_active_count`, `claim_enqueue_latency_seconds`, `claim_work_priority_total{kind,priority_class}`, `claim_eligibility_read_errors_total` | [claim-machine](claim-machine.md). **Postgres latency is always observed as 0**: the returned lease has no enqueue time |
| `worker_tasks_total{worker,kind,status}`, `worker_task_duration_seconds` | Lease acquire to release, every claim lane |
| `turns_total{binding_ref,status}`, `turn_duration_seconds` | Every turn exit; `status` includes `tool_turn_cap` and `overridden` (another path ended the row). `binding_ref` is the agent or graph id |
| `sessions_active{workspace_id}` | Inc/dec around the turn body; an idle workspace has no series |
| `compaction_outcomes_total{outcome}` | `pruned`, `summarised`, `unreducible`, `skipped`, `insufficient`. A rising `unreducible` (reason `fixed_over_budget`) means an agent's system prompt and tools do not fit its window |
| `compaction_soft_note_total`, `compaction_soft_edits_total{op}` | Soft-compaction warnings sent and history edits made |
| `session_interrupts_via_poll_total{reason}`, `session_interrupt_publish_failures_total` | Stops found on the row. `missed_while_running` means the bus is dropping Stops (delayed by at most the 2 s poll, not lost) |
| `session_completed_turn_noop_total`, `session_park_stash_applied_total`, `session_resume_noop_total` | A claim finding work already done because a release never committed. A steady rate means releases are failing |
| `gate_respond_total{kind,gate_token}` | Whether a decision named the pending gate (`matched`, `stale`, `absent`) |
| `session_wake_gate_refused_total`, `session_wake_stale_refused_total` | Replay protection working; a steady rate means redelivery or clock skew |
| `channel_events_normalized_total`, `..._matched_total`, `..._dispatched_total`, `channel_events_skipped_total{reason}`, `reply_binding_resolutions_total{scope}`, `discord_gate_token_dropped_total` | [channels](../subsystems/channels.md). A dropped Discord token means ids are too long for its 100-character limit |
| `tool_wait_malformed_scoped_id_total{site}`, `tool_wait_reconcile_candidates_total{source}`, `tool_wait_reconcile_outcomes_total{source,outcome}` | Tool-wait repair. Any malformed id is a bug in the id mint; one batch can count more than once |
| `storage_cas_drift_total{model}` | A guarded write refused although the row still matched: a serialisation disagreement ([storage](storage.md)) |
| `message_write_abandoned_total` | A workspace did not accept session records within `session_message_write_timeout_seconds`; they are lost and the writer closes |

Every declared family has a writer: a test fails for one with none, unless it is in the (empty) `KNOWN_UNWRITTEN` list.

**Failed turns on the event log.** Every failed turn emits `session.turn_failed` with `{code, ended, parent_session_id}` (the failure's code, or the stop reason), including an interactive session that only rests after a transport failure. `session.ended` fires only for an ended session, so automation that watches for failures watches `turn_failed`.

**Prompt-estimate ratio.** The estimate is the figure the compaction trigger computes (system prompt, history and tool schemas) on the prompt as sent. Above 1 the heuristic undercounts and the trigger fires late. A call with no usage, or zero input tokens, records nothing. Only a completed call is observed: one whose stream raises at any point, or that a Stop interrupts before its end, records no ratio. The label is the provider only. The same estimate is on the `llm_call` record as `estimated_input_tokens`.

### Per-call records and the timeline

Per-call detail is a **record**, not a metric: the agent loop emits one `llm_call` event per model call and `translate_stream_event` stores it as an `llm_call` record (identity, tokens, duration, status; the estimate, window, cached tokens and `guard` when known; `no_done` for a call that gets no `done`). Transcript views hide it; the paged messages read returns it. `scripts/analyse_estimate_ratio.py` reads those records to judge the estimate.

`GET /v1/sessions/{session_id}/turns/{turn_no}/timeline` returns one turn's tree (`primer/session/timeline.py`), derived from the session's `messages.jsonl` and `turns.jsonl`; it needs no trace backend and works on old sessions.

- `turn_no` counts windows over the unfolded record stream, so compaction and rewind do not renumber turns.
- A failed turn is one window (`terminals.TurnWindowScanner`), and a graph turn is one window however many nodes finished.
- The envelope comes from the matching run of `turns.jsonl` events; a park and its resume are one run.
- Delegated calls nest under the call that delegated, by run id and call id.

`GET /v1/workers/stats` returns the per-lane task counters as JSON for the console dashboard.

### Turn logs

`TurnLogEvent` (`primer/model/turn_log.py`) covers `started`, `completed`, `failed`, `yielded`, `resumed`, `cancelled`, `phase` and the two graph superstep events. Writers:

| Writer | Used by |
|---|---|
| `WorkspaceTurnLogWriter` | session dispatch and `WorkspaceGraphExecutor` (`graphs/<gsid>/turns.jsonl` and per node). It bypasses the git commit path, and reads the existing file on first append so a restart does not reuse `seq` |
| `StorageTurnLogWriter` | `StorageGraphExecutor`, rows keyed `(run_id, node_id)` |
| `NoopTurnLogWriter` | the default |

Read them at `GET /v1/sessions/{session_id}/turn_log` and `GET /v1/graphs/{graph_id}/runs/{run_id}/turn_log` (plus the per-node route), paged by `limit`, `offset` and `since_seq`.

## 6. Wiring

In the lifespan (`primer/api/_app_lifespan.py`), after storage is ready: size the span buffer, `tracing.setup`, then log correlation when enabled. `trace_llm_io` is passed to the `ProviderRegistry`, which builds every adapter with it. `create_app` mounts `/metrics` (before the error handlers) when `enabled` and `metrics_enabled` are both true.

**`/metrics` needs a signed-in admin.** The registry names workspaces, providers and models, so `MetricsGate` (`primer/api/metrics_gate.py`) answers 401 without a user and 403 below admin. A scraper uses an admin's API token as a bearer token on `/metrics/` (the bare path redirects):

```yaml
scrape_configs:
  - job_name: primer
    metrics_path: /metrics/
    authorization: {type: Bearer, credentials_file: /etc/prometheus/primer.token}
```

With auth off the gate passes. Set `observability.metrics_public: true` only where the network protects the port.

With the Postgres claim engine a background task samples `claim_queue_depth` and `claim_active_count` every 10 s from the database (every kind each pass, so idle kinds read 0). An expired lease shows in neither gauge until another worker picks it up, so a stuck lease is invisible to both.

The log buffer is installed by `configure_logging` and the span buffer by `tracing.setup`, with no observability switch of their own.

### Event attribution

Every row of the platform event log (`GET /v1/events`, admin only) carries an `actor`; the rules are in [access-control](access-control.md).

## 7. Testing patterns

`reset_for_test()` gives each test a fresh registry. Span call sites run without a provider. `tests/observability/` walks the whole registry for unreviewed labels, scans for unsafe span opening and checks every family has a writer; `tests/e2e/test_observability.py` covers the running app. `tests/distributed/` runs only with `-m distributed`.

## 8. Historical decisions

- **A dedicated registry** keeps `/metrics` to Primer's series and makes test reset possible.
- **`trace_llm_io` is opt-in**, because prompt text would reach whatever APM receives the export.
- **Log correlation adds record attributes** instead of replacing the JSON formatter.
- **Each auto-instrumentor is isolated**, so one missing package does not take out tracing.
- **The turn-log writers live under `observability/`**, because sessions and both graph executors share them; `to_problem_details` copies the error map so this layer does not import the API.
- **`/metrics` was first left open** for Prometheus and is now admin only.
