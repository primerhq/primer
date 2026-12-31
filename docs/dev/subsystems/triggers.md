# Triggers

## 1. Purpose

A trigger is something that fires later: once at a time, on a cron schedule, on an HTTP POST, or on a channel event.
A subscription says what each fire does: start a session, send text to one, or wake one that is waiting. This page
covers the models, the fire path, the webhook door, and who a fired run acts as.

## 2. Conceptual model

A `Trigger` carries only the fire source and the time. A `Subscription` carries the delivery rule and the payload
template, so one trigger can fan out to many destinations with different text.

| Trigger kind | Config | Fired by |
|---|---|---|
| `delayed` | `fire_at` | the claim engine, once |
| `scheduled` | `cron`, `timezone` (default `UTC`), `catchup` (`one`, `all`, `none`; default `one`) | the claim engine, per tick |
| `webhook` | `token`, `hmac_secret`, `interactive` (default false), `wait_timeout_seconds` (60, 1 to 600), `legacy_body_hmac` | `POST /v1/webhooks/{token}` |
| `channel` | `provider_id`, `channel_id` (omit for the whole provider), `interactive` (default true) | the inbound channel router |

| Subscription kind | Config | Effect |
|---|---|---|
| `agent_fresh_session` | `workspace_id`, `agent_id`, `base_runbook`, `priority`, `parent_session_id` | starts an agent session |
| `graph_fresh_session` | `workspace_id`, `graph_id`, `parent_session_id` | starts a graph session; the payload must be a JSON object |
| `session_append` | `session_id` | the rendered payload becomes a user message on that session |
| `parked_session` | `session_id`, `tool_call_id`, `parked_at` | wakes a wait or a park; only the subscribe tools write it |
| `resume_failed` | `session_id` or `workspace_id`, exactly one | restarts the sessions that ended `failed`; adds no message |

Only webhook and channel triggers have `interactive`: somebody is waiting for the answer. `delayed` and `scheduled`
configs forbid extra fields, so the flag is a 422 on them instead of being silently dropped. With `interactive` off, a
channel thread takes the message in silently and the reply binding is `quiet`.

A fire builds a `fire_context` (`trigger_id`, `trigger_slug`, `kind`, `fired_at`, `scheduled_for`, `fire_id`, and
`event` for a channel fire). `scheduled_for` is the tick of a clock fire, else null. Each subscription renders its
`payload_template` against this context. `fire_id` is `fire-{trigger_id}-{ms}`, keyed on the tick, else on the wall
clock; it is a correlation token, not a stored row.

## 3. Architecture patterns implemented

- [Claim machine](../architecture/claim-machine.md): a clock trigger is a claim kind (`ClaimKind.TRIGGER`), not a
  timer. [Workers](../architecture/worker-system.md) fire the claimed lease.
- [Storage](../architecture/storage.md): triggers and subscriptions are `Storage[T]` rows with discriminated configs.
- [REST conventions](../architecture/rest-api.md): the REST routes and the `trigger` toolset are thin adapters over
  one service, `primer/trigger/service.py`, so validation and error codes are the same on both.
- Registries: sources (`get_source`) and subscriber dispatchers (`register` at import; `primer/trigger/dispatch.py`
  imports all five).

## 4. Code layout

| Path | What it holds |
|---|---|
| `primer/model/trigger.py` | rows, config unions, slug rule |
| `primer/trigger/service.py` | every mutation, `fire_now`, claim-lease upkeep, the access checks |
| `primer/trigger/dispatch.py` | `fire_trigger`: the fan-out and its bookkeeping |
| `primer/trigger/cron.py` | cron and timezone checks, which ticks one claim fires |
| `primer/trigger/sources/`, `subscribers/` | one file per trigger kind and per subscription kind |
| `primer/trigger/owner.py`, `reach.py`, `channel_access.py` | run-as identity, target access, channel access |
| `primer/trigger/hold.py`, `skip_claim.py`, `webhook_retention.py`, `row_writes.py` | the interactive hold, the skip gate, pruning, field-scoped writes |
| `primer/claim/adapters/triggers.py` | claim eligibility and the release rule |
| `primer/worker/engine_handlers.py` | `run_engine_trigger` |
| `primer/api/routers/triggers.py`, `webhooks.py` | REST and the public webhook |
| `primer/toolset/trigger.py` | the `trigger` tools and the two subscribe tools' handlers |
| `primer/channel/event_dispatch.py` | `ChannelEventRouter`, which fires channel triggers |
| `web/src/features/platform/connections/TriggersPage.tsx` | the console page |

## 5. Data model

**`Trigger`**: `slug` (unique, `^[a-z][a-z0-9-]{1,63}$`, no `__`), `name`, `description`, `config`, `enabled`,
`next_fire_at`, `last_fired_at`, `last_fired_id`, `last_fire_error` (JSON `{code, subscription_id, message}`),
`owner` (who last saved it) and `access` (who may use it). A time without a zone is read as UTC, on input and from a
stored row: a naive value on a claim lease stopped all claiming on SQLite. Webhook and channel triggers always have
`next_fire_at` null and are never claimed.

**`Subscription`**: `trigger_id`, `config`, `payload_template` (sandboxed Jinja2, strict undefined), `parallelism`
(`skip`, the default, or `queue`), `enabled`, `description`, `last_fired_at`, `last_fire_error` (JSON
`{code, message, fire_id, scheduled_for}`, cleared by the next clean delivery), `owner`, and, for channel bindings,
`event_matcher` and `reply_target`. A stored `parallelism` outside the two values reads as `skip`; a request with one is
refused. `reach` is still on the model and is no longer read or written.

- `ReplyTarget` is `source_thread`, `source_room`, `none` or an explicit `{channel_id, anchor}`; see
  [channels](channels.md). `dm_sender` is refused on every write and still reads from a stored row.
- `EventMatcher` (`primer/model/event_matcher.py`) is an AND of the fields that are set. `text_pattern` is user input
  run by the platform: at most 1000 characters, checked by `primer/common/user_regex.py` (nested unbounded repeats and
  other costly constructs are a 422 `text_pattern_unsafe`), and compiled with the engine that matches it. Each search
  has 10 ms and one channel event 100 ms in all, split into equal shares per owning user. A timeout or a spent share is
  a non-match; the subscription reports `skipped_match_budget`.

`WebhookDelivery` is one row per POST: its status, and `fire_id` and `results` for the poll endpoint.

## 6. Lifecycle

### Clock triggers

`create_trigger` computes `next_fire_at` and arms a lease. A claim is eligible when the trigger is enabled, is
`delayed` or `scheduled`, and `next_fire_at <= now()`. A save that disables a trigger, and a delete, drop the lease; a
save that enables it arms it again. The in-memory engine loses its leases on restart, so `recover_trigger_leases` arms
them again from the rows.

**What one claim fires.** `run_engine_trigger` fires each planned tick through `fire_trigger`, oldest first, with it as
`scheduled_for`.

- A `delayed` trigger fires once, for `fire_at`. A `fire_now` before that time does not count as this fire.
- A `scheduled` trigger always fires the due tick (the latest tick at or before now) exactly once. Ticks it missed
  since `next_fire_at` are added by `catchup`: `none` adds none, `one` the most recent, `all` each, at most 64
  (`CATCHUP_LIMIT`).
- A claim more than 5 s early fires nothing and gives the lease back.
- A catch-up fire that raises is logged and the next one still runs.
- A claim delivered again after a lost release skips the ticks up to `last_fired_id`. A fan-out cut short recorded no
  marker, so that tick fires again: at least once, not exactly once.

**Release** (`TriggerClaimAdapter.on_release`). A `scheduled` trigger advances past the tick it fired, not past now, so a
tick that came due while the fire ran is not lost. A `delayed` trigger is disabled once its fire finished; a fire that
raised before that stays armed and is retried with a backoff. Missed ticks are counted from `next_fire_at`, not from
`last_fired_at`, which a `fire_now` or a long disable would distort.

The in-memory engine does not run the eligibility SQL, so the handler also requeues a fired lease to the next tick and
drops one with no next tick. Without this a released lease is claimable at once and re-fires in a loop.

### The fan-out

`fire_trigger` returns `skipped=True` for a missing or disabled trigger, and for a `fire_id` equal to `last_fired_id`.
Otherwise it emits `trigger.fired`, loads the enabled subscriptions (pages of 200, at most 10,000), and for each one:
checks `event_matcher`, renders the payload, and dispatches by kind. A failure of one subscription never stops the
others. Outcomes and `last_fired_id` are written after the whole fan-out, and only as their own fields, so an edit made
meanwhile survives. A fire that dies part way leaves no marker, and its redelivery reaches every subscription again.
`fire_now` has no tick, so a repeated call is a new fire.

**`parallelism`.** On `session_append`, `skip` drops the text while a turn is open and `queue` queues it. On a
fresh-session kind, `queue` starts a session on every fire. `skip` makes "is a session of this subscription still live?"
and the create atomic across processes (a session waiting for a person counts as live, so it holds the next run back
until somebody answers): a `TriggerSkipClaim` row per subscription (expires after 60 s if its holder
dies) with a per-subscription asyncio lock in front. A fire that loses the claim is `skipped_subscription_claimed`; a
live session gives `skipped_subscription_busy`. A fire that carries a channel event never skips as busy: it reaches a
fresh-session subscriber only for a new thread, and skipping would drop the thread's first message.

A failed delivery is recorded twice: on the subscription (latest state) and as a `trigger.delivery_failed` event, the
only history, which admins can read. The stored `error_message` has URLs and bearer tokens removed and is cut at 300
characters. There is no redelivery.

### Channel fires

`ChannelEventRouter` first gives a reply that continues a conversation to the correlation store; such a reply never
fans out. A new event fires every matching `channel` trigger with the event in `fire_context["event"]`, and each
subscription's `reply_target` sets the session's reply binding.

### Webhook fires

A non-interactive POST is answered 202 `{delivery_id, status: "accepted"}` and dispatched in the background. An
interactive one holds up to `wait_timeout_seconds`, then returns 200 `{fire_id, results}`, or 202 with
`status: "pending"` while the hold keeps running and writes its result to the delivery row for
`GET /v1/webhooks/{token}/deliveries/{delivery_id}`.

The hold (`primer/trigger/hold.py`) subscribes to the completion bus before it fires, then waits for
`session:{sid}:terminal` of each session the fire created. The bus is not durable, so the hold also reads the pending
session rows every 2 s; an ended or vanished row releases it. A hold ends after an hour at the latest.

Each run's `final_text` is read from its transcript as the channel relay reads it. It is null when the latest turn did
not complete: a `cancelled` or `error` record or a failed `done` ends it, text follows the last terminal record, or the
row says `cancelled`, `failed`, `force_deleted` or `workspace_lost`. A completed graph run answers with its top-level
End outputs instead.

Two limits. The read is not tied to the run's turn, so a steer that already started the next turn changes the answer.
And with several top-level End outputs, one that only repeats a subgraph's output can be missing from the joined text.

**Webhook delivery recovery.** At boot each API process dispatches `pending` deliveries older than
`PRIMER_WEBHOOK_RECOVERY_GRACE_SECS` (default 300), checks the younger ones once later, and fails a row after 3
attempts. No lock is taken, so in a rolling deploy a delivery still being dispatched by a draining process can run
twice; a larger grace makes that rarer and recovery slower.

**Retention.** A leader-elected pruner deletes `done` and `failed` deliveries whose `completed_at` is older than
`webhook_delivery_retention_days` (default 30), 100 per pass. It never deletes a `pending` row.

### The subscribe tools

`workspace_ext__subscribe_to_trigger` and `workspace_ext__subscribe_to_channel_event` write a `parked_session`
subscription **before** they yield, so a fire cannot miss it. In a session the call becomes a stored wait: it returns
at once with a `wait_id`, and the result arrives later as a message ([sessions](sessions.md), section 12). Inside a
graph node the call parks instead. Neither has a time limit: it ends when the trigger fires or somebody stops it. The wake key is
`trigger:{session_id}:{trigger_id}`, so one session's fire cannot wake another's.

The `parked_session` dispatcher fires the waits its subscription created, else wakes the park: it stores the wake as a
`session.wake` event, publishes it on the bus, then deletes the one-shot subscription. The park has no deadline, so the
stored event is what replays a lost publish or a failed flip.

| Park state at the fire | Result |
|---|---|
| not landed yet, or a park being resumed | `skipped_park_pending`, subscription kept |
| the pending entry is a sibling of the graph's primary gate | `skipped_not_primary_gate`, kept |
| ended, missing, another call, or the entry names another subscription | `skipped_session_unparked`, subscription deleted |

A provider reuses `tool_call_id` across rounds, so the park's pending entry must carry this subscription's id.

A kept subscription is woken by a later fire. A one-time trigger has none, so `WaitSweeper` looks every 15 s for rows its
only fire passed over (`wake_after_only_fire`) and delivers that fire. A wait the fire is refused for ends with
`{cancelled: true, cancel_reason}`.

**Deleting.** A deleted source never fires and a wait has no time limit, so `delete_trigger` and `delete_subscription`
first end every wait on the rows (`end_waits_for_deleted`, the same lookup as a fire): a stored wait, a park, a tool
job's gate, a graph node behind another gate. The result is `{cancelled: true, cancel_reason}`, stored before the row
goes, and no fire refusal applies to it. While a session is still writing its park the delete answers a conflict and
can be called again. A disabled trigger keeps its waits.

The resume result is `{ok, fire_context, payload}` for a fire, `{timed_out: true, ...}` at the cap and
`{cancelled: true, ...}` for a cancel. The resume hook deletes the subscription of a timed-out or cancelled wait; a row it
could not delete goes with a later fire.

## 7. Persistence

`Trigger`, `Subscription`, `WebhookDelivery`, `WebhookSignature` and `TriggerSkipClaim` are storage rows. Slug
uniqueness is a lookup before create. `delete_trigger` reads all subscriptions first (deleting while paging skips
rows), ends their waits, deletes them, then the trigger, and stops on any error other than "already gone", so the delete
can be retried.
The lease is a row of the claim engine's table, with `next_attempt_at = next_fire_at`.

## 8. Public surfaces

**REST** (`/v1/triggers`):

| Route | Notes |
|---|---|
| `POST /v1/triggers`, `GET /v1/triggers` (`?kind`, `?enabled`) | create, list |
| `GET`, `PUT`, `DELETE /v1/triggers/{id}` | `config.kind` cannot change (409 `trigger_kind_immutable`) |
| `POST /v1/triggers/{id}/fire_now` | 200 also for a disabled trigger, with `skipped: true` |
| `POST /v1/triggers/{id}/rotate_token` | webhook only |
| `GET`, `PUT /v1/triggers/{id}/access` | sharing |
| `.../{id}/subscriptions`, `.../subscriptions/{sid}` | CRUD; an omitted field and an explicit null differ |

The `system__create_channel_binding`, `list_channel_bindings` and `delete_channel_binding` tools are wrappers over the
same subscription service functions.

**Public webhook** (no auth, the token is the credential):

- `POST /v1/webhooks/{token}`: 60 requests a minute per token and process; body at most 1 MB, refused before it is
  buffered; optional HMAC (below).
- `GET /v1/webhooks/{token}/deliveries/{delivery_id}`: same token, same rate bucket.
- The `webhooks__receive_webhook` tool runs the same handler with a base64 `body`, `signature`, `timestamp` and
  `query`; tool policy still applies.

**HMAC.** With `hmac_secret` set the caller sends `X-Primer-Signature: sha256=<hex>`. With `X-Primer-Timestamp` (unix
seconds, 5 minute window) the MAC covers `"<timestamp>\n<raw body>"`, and an accepted signature is refused a second time,
across replicas through a `WebhookSignature` row. A body-only MAC is accepted only while `legacy_body_hmac` is true and
cannot be replay-protected. The field defaults true so stored triggers keep their senders; `create_trigger` stores
false unless the creator set it, and an update keeps the stored value unless it names the field.

**Error codes** (in `extensions.code`; `detail` is the message string):

| Status | Codes |
|---|---|
| 401 | `hmac_mismatch`, `timestamp_invalid`, `timestamp_stale`, `timestamp_required`, `replayed` |
| 403 | `access_denied`, `webhook_disabled` |
| 404 | `trigger_not_found`, `subscription_not_found`, `webhook_not_found`, `delivery_not_found` |
| 409 | `trigger_slug_conflict`, `trigger_kind_immutable`, a delete while a session is still starting to wait |
| 413, 429 | `payload_too_large`, `rate_limited` |
| 422 | `cron_invalid`, `timezone_invalid`, `not_a_webhook_trigger`, `webhook_token_invalid`, `parked_session_only_from_yield`, `reply_target_channel_not_found`, `text_pattern_unsafe` |

**Tools.** The `trigger` toolset: `trigger__list`, `trigger__get`, `trigger__create`, `trigger__update`,
`trigger__delete`, `trigger__fire_now`, `trigger__list_subscriptions`, `trigger__get_subscription`,
`trigger__create_subscription`, `trigger__update_subscription`, `trigger__delete_subscription`. They share the service,
so `fire_now` from a tool delivers exactly as the route does.

**Console.** Platform, Triggers: list, create and edit, enable, fire now, delete, and a detail view with a test fire.
It does not manage subscriptions.

## 9. Internal contracts

**Source** (`primer/trigger/sources/`): `kind`, `eligible_for_claim` (true for the two clock kinds),
`compute_next_fire_at`, `build_fire_context`.

**Dispatcher** (`primer/trigger/subscribers/`): `dispatch(sub, rendered_payload, fire_context, fire_id, deps)` returns
`ok`, `skipped`, `error_code`, `error_message`, `artefact_id`. `ok` covers a delivery and a deliberate skip.

**Fire classification.** `fire_trigger` freezes `TriggerFireMetadata(trigger_id, kind, interactive)` from the row it
loaded and gives each subscriber its own copy, so a payload field or an edit during the fan-out cannot change it. It
grants no authorization. An interactive fire starts its session at priority 0, any other at the agent's or graph's
`default_priority`; an `agent_fresh_session` subscription's `priority` overrides both.

**Fresh sessions.** The agent or graph is read at fire time, so an edit takes effect on the next fire. A
`base_runbook` must be a page under `runbooks/` of the system wiki; it is checked at save and read again at each fire,
so a removed page fails the fire with its name. `parent_session_id` makes each fired session a child of that session;
the save refuses a session that does not exist or whose workspace the owner lacks full on, and one gone at fire time
still fires, without a parent. A stored `report_to_session_id` is read as `parent_session_id`.

**Steering.** `deliver_steer` (`primer/session/steer_delivery.py`) is the one path that puts text on a session, for
`session_append` and channel replies alike: text that arrives during a turn is queued, never a second user input. It
answers `woken`, `queued`, `skipped_busy` or `missing`; an operator's Cancel is final.

**Resume failed.** A `resume_failed` subscription restarts sessions instead of delivering text: with a `session_id`,
that session and every session below it; with a `workspace_id`, all of the workspace. Only sessions that ended `failed`
are restarted. Cancelled, finished, paused and working ones are left alone, and so is one that ended because its
workspace was lost: that reason also ends idle sessions. A graph that failed because an approval was refused, cancelled
or ran out of time is left alone too: a restart would only ask again. No message is added, so the config takes no
`payload_template`. An agent goes on from its history; a graph runs again from its Begin node.

The restarted turn runs as the person whose input it still has to answer, not as the subscription's owner. Neither that
person nor the session's creator may outrank the fire, and the owner needs full access to each session's workspace.
`resume_failed_session` (`primer/session/reset.py`) reopens and starts the session in one write, so a pause, a message or
a stopped worker never finds it reopened but not started.

The fire answers `ok` with the first restarted session as `artefact_id`, else `skipped_nothing_failed`,
`skipped_session_missing`, `skipped_not_resumable` (it changed meanwhile, or its workspace is gone), `resume_refused`
(access or rank) or `dispatch_failed`. A session that could not be started again stays `failed` for the next fire. A
session that waits to ask its model again has not failed and needs no trigger.

### Who a fire runs as

A fired run is its owners', never an internal actor that passes every role check.

- `Trigger.owner` and `Subscription.owner` are set by the server on every create and update, never read from a body.
  Saving a row takes it over, so editing an admin's subscription lowers it to the editor's rank.
- A fresh session's initiator (`principal_for_fire`) is the subscription owner, ranked by the lower of the two owners'
  roles. Roles are read again at fire time, and the role recorded at save is a ceiling, so a capped run cannot save a
  trigger that fires with more.
- A missing or disabled trigger owner, and a row with no owner, rank at most `user`. A subscription owner that cannot be
  resolved fails the fire (`owner_unresolvable`) before any session is made.
- `session_append` and `parked_session` steer an existing session: if its initiator outranks the fire, nothing is
  delivered (`steer_outranks_fire`).
- A call inside a delegated run records no owner. Run-as is never transferred: handing a deleted user's things to
  another user disables the triggers that ran as them.

### Access

A trigger is owned; a subscription inherits its trigger. Every function of `service.py` that takes `person` asks
first; `person=None` is an internal call and is not gated, so each door must pass the caller
(`tests/trigger/test_service_calls_name_the_person.py` fails on one that does not).

| Level | May |
|---|---|
| read | see the trigger and its subscriptions, list channel bindings, wait on it |
| full | update, fire now, create, update and delete subscriptions and bindings |
| owner | delete, rotate the webhook token, change sharing |

A trigger the caller cannot read answers as one that does not exist. Too low a level is a 403 `access_denied` (tool
`type=forbidden`) and nothing changes. Saving a channel trigger also needs read on its channel; a provider-wide one is
admin only. See [access control](../architecture/access-control.md).

**Targets.** A subscription is a deferred action, so its owner must hold full on the target's workspace:

- at save: an unknown or inaccessible workspace or session answers not-found alike, and nothing is stored;
- at every fire: an owner who lost access is a failed delivery, `target_out_of_reach`; a row with no owner never fires.

The same rule covers the doors: a trigger with any subscription whose target the caller holds no full on answers as
unknown to update, fire now and delete, and list, get and delete of that subscription treat it as unknown.

### The webhook token and secret

The token is the webhook's only credential, and a POST body becomes the first message of every run it starts.

- It is server-minted (64 hex characters) and served only to the run-as owner and admins (`may_manage_trigger`);
  everyone else gets a mask (`view_for`), and so does every MCP tool call. The server log masks it too
  ([observability](../architecture/observability.md)).
- Changing the token or `hmac_secret` needs owner. An empty, masked or echoed token keeps the stored one; a masked
  secret keeps the stored secret, and a config without a secret removes it.
- When an owner-level save moves a webhook trigger to a different run-as owner, a new token is minted.
- Writes are guarded on the sharing revision only: a sharing change meanwhile is a 409, but two saves are still
  last-writer-wins on the other fields.

### Waiting for events

`primer/events/visibility.py` is the one rule for what a non-admin sees of the event log, for `GET /v1/events` and
`system__wait_for_event`.

- Visible kinds are the `session.`, `workspace.` and `canvas.` prefixes plus `tool.called`, `turn.started`,
  `trigger.fired`, `llm.called` and `wait.changed`. `session.wake` is never visible.
- A non-admin wait is refused (`type=forbidden`, nothing stored) if it names another kind, passes an `expr` or a
  `regex` matcher (both run inside the shared dispatcher), or can match `canvas.*` without an `eq` matcher on its own
  workspace or session.
- A non-admin wait is pinned to one workspace the person can read, unless an `eq` matcher names the run's own children
  or a session the person can read. Every delivery checks the person on the event's workspace.
- An admin `expr` may not use the `opa` package or template strings, has 0.5 s on its own thread and counts as no match
  past it. A field regex has at most 1000 characters and 10 ms per search.
- A woken wait gets a redacted envelope, since it becomes the agent's transcript.

**Canvas input never leaves its session through the event log.** A canvas event's `value` and `data` (what a user
entered) are removed from every wake and from every non-admin's feed, and a non-admin may not match on them. Only an
admin's `GET /v1/events` serves them. The session's own reads (its transcript, its canvas, `canvas_get`, `canvas_wait`)
do include them, for readers of its workspace.

## 10. Testing patterns

`tests/trigger/` drives the service and the dispatchers over in-memory storage and bus and asserts on `FireResult`
envelopes; catch-up tests use a fake clock. `tests/api/test_triggers_router.py` and
`tests/api/test_webhook_endpoint.py` cover the routes, `tests/events/` the wait rules.

## 11. Historical decisions

- **One trigger primitive, no separate schedule resource.** A schedule is one trigger with one subscription.
- **Payload on the subscription**, so one trigger can render differently per destination.
- **Clock triggers ride the claim engine**, which already gives one claim per trigger without a leader.
- **The 64-fire catch-up cap is a constant**, not a per-trigger field.
- **The wait cap bounds the caller's wait, not the hold**, so a slow run still gets its result recorded.
- **The rate limit is per process.** The token is the real authentication.
- **The signature covers raw bytes**, never a normalised JSON body.
