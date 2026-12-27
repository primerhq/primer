# Compaction

## 1. Purpose

Compaction keeps a session's history inside the model's context window. There are three ways it happens: the automatic (hard) compaction before a turn, the forced compaction after a provider rejects the prompt, and the opt-in soft compaction where the agent edits its own context. The turn loop that calls them is in [agents](agents.md); the session log they write to is in [sessions](sessions.md).

## 2. Conceptual model

A prompt is a **fixed part** (system prompt and tool schemas, sent on every call and never given back), the **history** and the **new messages**. The **budget** is the context window minus the reserved output (`DEFAULT_RESERVED_OUTPUT` 8192, clamped to half the window), and the **trigger** is `trigger_ratio` times the budget. Tier 1 prunes old tool outputs; tier 2 summarises the head of the history and keeps a tail. A tier-2 result is persisted as a **marker**: a synthetic assistant message `[earlier conversation compacted on <ts>]` that also carries the kept tail.

The window comes from `lookup_context_length`: the resolved profile's `context_length`, else `MODEL_CONTEXT_FALLBACK`, else 100,000.

## 3. Architecture patterns implemented

- **One strategy, two entry points.** `_BaseAgentExecutor` calls `CompactionStrategy.maybe_compact`; `compaction_mixin` exposes `should_compact`, `apply_compaction` and `force_compact` as free functions. Both converge on `CompactionStrategy._tier2`. The mixin counts with `primer.llm.counting.count_prompt_tokens` and reserves 2000 output tokens (`DEFAULT_RESERVED_OUTPUT_TOKENS`), so its threshold differs slightly from the strategy's.
- **Pure functions for the risky parts.** The tail split, the summariser's input reduction and the pruning take messages and return messages.
- **Guards see only the outgoing prompt.** Soft compaction and the overflow replay change what is sent, never what a park or the log keeps.

## 4. Code layout

| Path | Responsibility |
| --- | --- |
| `primer/agent/compaction.py` | `CompactionStrategy`, `CompactedTurn`, outcomes, `estimate_fixed_overhead`, `lookup_context_length`. |
| `primer/agent/compaction_mixin.py` | Stateless `should_compact`, `apply_compaction`, `force_compact`. |
| `primer/agent/tail.py` | `tail_split` and `split_for_compaction` (what tier 2 uses). |
| `primer/agent/prune.py` | `prune_prompt`, `PruneSet`. |
| `primer/agent/summary_input.py` | `reduce_summary_input`, `size_summariser_input` for the summariser's own overflow. |
| `primer/agent/overflow.py` | `ReplayGuard`, `cap_newest_round`. |
| `primer/common/context_overflow.py` | `is_context_overflow`, `output_cap_never_fits`, `output_cap_warning`. |
| `primer/agent/soft_compaction.py`, `context_tools.py`, `context_edits.py` | The soft guard, the `ctx__delete` and `ctx__replace` tools, their checks. |
| `primer/workspace/session.py` | `HistoryFold`, `reconstruct_compacted_history`: markers and edits folded on read. |
| `primer/api/routers/workspaces.py` | `compact_session_endpoint`, the manual route. |

## 5. Data model

Agent fields (`primer/model/agent.py`):

| Field | Default | Effect |
| --- | --- | --- |
| `compaction_trigger_ratio` | unset (0.90) | Fraction of the budget, in (0, 1], at which tier compaction starts. |
| `compaction_prune_per_output_tokens` | unset (20,000) | Tier 1 threshold per tool output. |
| `compaction_prune_total_threshold` | unset (40,000) | Tier 1 threshold on the total. |
| `compaction_prompt` | empty | Extra instructions for the summariser. |
| `compaction_tool_access` | false | The summariser call gets the agent's tools, in a bounded loop (`max_tool_turns`) that does not enter the history; yielding tools answer with an error. |
| `soft_compaction.trigger_ratio` | unset (off) | In (0, 1) and below the hard trigger, or the agent is refused. |

An unset field keeps the strategy's default, and an injected strategy wins over the fields. Strategy constants: `DEFAULT_TAIL_TURNS` 4, `tail_budget_fraction` 0.5, `summary_max_tokens` 4096, `DEFAULT_PRUNE_RECENT_KEEP` 8 (the newest tool outputs tier 1 never elides). The seeded agents ship soft compaction at 0.8.

## 6. Lifecycle

### Before the turn

The trigger compares `history + new_messages + fixed overhead` (computed once per `invoke`, `fixed_overhead_tokens`, from the same tool catalogue the loop gets). Below the trigger nothing happens. Tier 1 runs first. Every outcome is counted on `compaction_outcomes_total{outcome}`:

| Outcome | Meaning |
| --- | --- |
| `pruned` | Tier 1 was enough. |
| `summarised` | Tier 2 wrote a marker under the trigger. |
| `insufficient` | A marker was written and the prompt is still at or over the trigger. |
| `unreducible` | No marker and no summariser call: `empty_head`, `fixed_over_budget` (the fixed part fills the budget), `protected_over_budget` (fixed part plus the protected input fills it). |
| `skipped` | `cannot_reach_trigger` (even the smallest result is at or over the trigger while the prompt still fits), or `recently_compacted` (it does not fit the budget but has grown less than one summary allowance since the last marker). |

A prompt over the window is compacted whatever it grew by, and a forced compaction never skips. On the proactive path the prompt is sent even after a bad verdict.

### The tail

`split_for_compaction` starts the tail at the `tail_turns`-th most recent assistant message, then:

1. Always keeps the current turn's unanswered user messages and its newest tool round. Earlier rounds of the same turn are summarised oldest first once the tail is over budget, and the history reads `[user run, summary, newest rounds]`; the marker records `summary_after`.
2. Cuts only on unit boundaries: an assistant message with tool calls and every tool message answering it is one unit.
3. Bounds the tail by `min(tail_budget_fraction * room, room - summary_max_tokens)`, where `room` is the trigger minus everything that is not history. When nothing is left to summarise, the tail shrinks to its floor, so a forced compaction still summarises.

Only the current turn's rounds are protected; rounds of an earlier turn that ended without a reply are ordinary history. The summary is a `CompactionSummary`, a `Message` subclass used as a tag: it is never written as a message line or stamped into a parked state (`refuse_compaction_summaries` fails loudly), and a second compaction in one turn folds it into the new one. Before concluding `insufficient` the result is measured again and, if the tail can shrink, summarised once more, text only, writing one marker.

### The summariser's own overflow

A context overflow of the summariser call is retried once, text only, on input from `reduce_summary_input`: tool results left out, then a rolling fold of at most 4 chunks cut at unit boundaries, then single large parts cut head and tail. A retry that overflows too, or a head that 4 chunks cannot hold, raises `SummariserOverflow` (413, `code` and `ended_detail` `summariser_overflow`). A tool-enabled summariser that overflows in a later round keeps its last summary text and records `tool_loop_cut_round`; tools never run twice.

### Overflow recovery (forced compaction)

`invoke` recovers once per turn, and only when the classifier says the prompt did not fit.

- **Classifier.** `is_context_overflow` prefers a provider code, matches only phrases about the input, and never matches a bare `max_tokens`. An output cap at or above the context window is an output-cap error, decided from the numbers in the message, not an overflow. It is conservative on purpose: a false positive replaces the history with a summary and then hits the same error again.
- **Yielded overflows.** Ollama and Gemini report the 400 as a fatal `Error` event. `_run_loop` passes `intercept_context_overflow=True`, so an overflow with no content yet is held back and raised as `TurnStreamOverflow`; only one terminal record is written. After content has streamed the turn fails as a plain stream failure with no recovery.
- **Aggregated profiles.** When every member overflows, the last member's `BadRequestError` surfaces (not a rate limit) with the rejecting member's window captured.
- **Cap fills the window.** If `output_cap_never_fits` for the agent's `max_output_tokens`, the turn ends `ContextOverflowUnrecoverable` before any compaction. `output_cap_warning` also says so in `GET /v1/agents/{id}/status` and in a log line at turn start; neither refuses, because some servers clamp.
- **The replay.** The completed tool rounds of the rejected attempt are reduced with ALREADY RAN placeholders (the default prune text would tell the model to run a side effect again) and folded into the history that is compacted. The replay is a fresh record under `ReplayGuard`, with `initial_tool_round` set so `max_tool_turns` still bounds the turn. Steers written meanwhile are carried over. No tool runs twice (but see the marker commit below), and a replay can park like any turn.
- **Failure.** A second rejection, an `unreducible` result that would resend the same prompt, or `fixed_over_budget` / `protected_over_budget` ends the turn with `ContextOverflowUnrecoverable` (413, `/errors/context-overflow-unrecoverable`, `code` and `ended_detail` `context_overflow_unrecoverable`). Its extensions say `forced_compaction`, `replay_attempted`, `persisted_rounds` and `summarised_rounds`.

## 7. Persistence

- **Marker.** `_replace_compacted_head` writes the summary, `kept_tail_messages`, `kept_tail_anchors`, `summary_after`, `tokens_before`, `tokens_after`, `fixed_overhead_tokens`, `outcome`, `unreducible` and `trigger_tokens`. It re-reads the history under the messages lock and appends lines that are not in its snapshot (steers) to the kept tail, because a marker folds every line before it.
- **Fold.** `reconstruct_compacted_history` returns `[summary, *kept_tail_messages, *later lines]` and applies `history_edit` records after the last marker. A tail with an unreadable entry is dropped whole and replaced by a note. The raw lines stay on disk; the kept tail is the pruned copy.
- **Note.** A verdict with no marker writes one `compaction_note` record per run of the same verdict.
- **Seq and commit safety.** The marker's seq comes from the turn's event-log writer (`bind_event_log`, `reserve_seq`). The marker commit is shielded, so a hard cancel waits up to `_MARKER_COMMIT_GRACE_S` (30s) from the first cancel; a lost-lease cancel is not held. A commit still unfinished at the grace is taken as landed (rounds are never written twice); if it then fails, those rounds are lost and the next turn runs their tools again.
- **Deferred steers.** While a marker commit is open the compaction window stays open, and `begin_compaction` / `end_compaction(token)` owns the flag so a late close cannot drain a later turn's window. Deferred steers live in memory only, so a restart loses them.

## 8. Public surfaces

- `POST /v1/workspaces/{workspace_id}/sessions/{session_id}/compact` (`compact_session_endpoint`): summarises the idle history. It counts the rendered system prompt (workspace fragment and `agents.md` included) but not tool schemas, so its figures are a floor. 409 if a steer or park moved the row, 422 if nothing can be summarised, 413 if the summariser cannot fit.
- `GET /v1/sessions/{session_id}` serves `soft_compaction_at` (null without `soft_compaction`) and `compaction_at`, the
  prompt sizes where the note and the summary act (`effective_budget` on the window the runtime budgets with), with
  `context_length`, `model_profile_id` and `usage.compacted_to_tokens` (the newest marker's `tokens_after`).
- The tap stream carries `compaction_note` and `history_edit` records and skips `compaction_marker`. Metrics: `compaction_outcomes_total`, `compaction_soft_note_total`, `compaction_soft_edits_total{op}`.
- `scripts/measure_fixed_overhead.py` measures the fixed part. A fixed part above half the trigger cannot be helped by compaction.

## 9. Internal contracts

### Soft compaction

With `soft_compaction` set, `invoke` builds one `SoftCompactionGuard` per turn and passes it as the loop's `budget=`; off changes nothing. The two tools are added before the fixed overhead is measured and answered by the guard outside the allowlist, approval and tool records.

- **Every call:** anchors (`[#n]`) and the tools are rendered identically, so the provider cache keeps working. When the estimate is at or above the soft trigger and below the hard one, one warning note is appended as the last user message; none at or above hard, and a note that would push the call to hard is not sent. The note is marked as the runtime's (`SOFT_NOTE_MARKER`) and ends telling the model to carry on (`SOFT_NOTE_CARRY_ON`). It names the fill, the budget, the tools, up to 10 largest messages and the agent's `compaction_prompt`.
- **Silence.** Once an edit is refused or frees nothing, the note stops for the rest of the turn, so a model repeating a bad edit is not nagged.
- **Anchors** are numbers in one stream of Message lines and replace summaries, never changed or reused; `strip_anchor` removes one a model imitates. Graph nodes and subagent runs number their own prompt (rebuilt on resume by `anchor_stream`).
- **Tools.** `ctx__delete(ids)` and `ctx__replace(first, last, text)` act on whole blocks (a call with its results) and never on the newest unanswered input; `text` is at most 16,000 characters (`REPLACE_TEXT_MAX`). Errors are `not-found`, `bad-request` or `validation-error` and change nothing.
- **Records.** Each accepted edit is one `history_edit` record (`op`, `anchors`, `count`, `tokens_before`, `tokens_after`, and `text` and `summary_anchor` for a replace), written with the turn's messages: a turn that writes nothing leaves no record. A rewind before it drops it, and a later marker supersedes it.
- Graph nodes and subagent runs have no automatic compaction, and a graph node with `response_format` has no tools, so soft compaction does not apply to it.

## 10. Testing patterns

`tests/agent/test_compaction.py`, `test_compaction_mixin.py`, `test_split_for_compaction.py`, `test_tier2_keeps_the_turn.py`, `test_fixed_overhead_compaction.py`, `test_summariser_overflow_recovery.py`, `test_overflow_recovery.py`, `test_overflow_replay_characterisation.py`; `tests/common/test_context_overflow.py`. `test_compaction_scripted_session.py` runs one session through every path and checks what each turn sent and wrote.

## 11. Historical decisions

- **The summariser uses the agent's own model.** A user-confirmed decision; a second model can be added later.
- **The hard trigger is 0.90.** An earlier 0.85 was tuned upward.
- **Compaction lives in free functions** so runners with no common base can share it.
- **`LLM.count_tokens` is abstract**, so each adapter chooses a native counter or raises `TokenCounterUnavailable`, and never returns a heuristic.
