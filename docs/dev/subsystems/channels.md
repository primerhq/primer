# Channels

## 1. Purpose

Channels connect sessions to Slack, Telegram and Discord. Outbound, a session's questions, approvals, `inform` messages
and final result are posted to a room. Inbound, **a platform thread is a session, 1:1**: a message steers the session
its thread is mapped to, or fires the channel triggers that start one. The core is `primer/channel/`; parking and
resume belong to the worker and sessions.

## 2. Conceptual model

| Term | Meaning |
|---|---|
| `ChannelProvider` | one platform's credentials (a Slack app, a Telegram bot, a Discord bot) |
| `Channel` | one room of a provider, by its `external_id`; `config.chats.enabled` says whether a message there may start a session |
| channel `Trigger` + `Subscription` | the inbound binding: an `EventMatcher`, an action and a `reply_target` ([triggers](triggers.md)) |
| reply binding | where a session's output goes: the session's own, else `Workspace.reply_binding`, else nowhere |
| `ChannelCorrelation` | the routing row, keyed `(channel_id, anchor)`: thread to session, plus the open gate if any |

The **anchor** is the thread id (Slack, Discord), the gate message id (Telegram), or `dm:<sender>` for a direct message,
so a DM continues one session. A correlation with `tool_call_id` set names an open question, and the next reply answers
it; without it the next reply steers the session. One channel serves many workspaces; the rows keep them apart.

## 3. Architecture patterns implemented

- **A thin adapter over two envelopes.** `ChannelAdapter` (`adapter.py`) declares `initialize`, `aclose`, `verify` and
  `post_prompt` (plus optional `collect_inbound_media`). The core speaks only `PromptEnvelope` and `ResponseEnvelope`
  (`primer/model/envelope.py`, outside `primer.channel` so the agent and worker need not import it).
- **Self-registering factories** (`factory.py`): each platform package registers on import; a platform SDK is imported
  only when a connection is built.
- **One connection per provider per process**, refcounted and serialised by the registry, because the platforms cap
  connections per token.
- **The database is the routing truth.** `(channel_id, anchor)` has a unique index and is written with one atomic
  upsert, so two workers cannot create two rows for one gate and resume it twice. In-memory caches are only speed-ups.
- **The event bus is the join point.** A reply publishes on the same `ask_user:{sid}:{tcid}` /
  `tool_approval:{sid}:{tcid}` key REST uses, and `mark_resumable` makes the first answer win.
- **One normaliser per platform**: nothing downstream sees an SDK type.

## 4. Code layout

| Path (under `primer/`) | Holds |
|---|---|
| `model/channel.py`, `channel_correlation.py`, `channel_event.py`, `event_matcher.py`, `envelope.py` | entities |
| `channel/checks.py` | write checks shared by REST and tools |
| `channel/event_dispatch.py`, `inbound_router.py`, `correlation.py` | inbound routing |
| `channel/inbox.py` | a reply to an open gate: approver check, choices, durable wake |
| `channel/reply_binding.py`, `dispatcher.py`, `session_relay.py` | outbound |
| `channel/{slack,telegram,discord}/` | adapter, connection, factory, normaliser, rendering |
| `channel/media.py`, `media_in.py`, `gate_tag.py` | attachments, gate ids in buttons |
| `channel/listener_owner.py`, `retirement.py` | who listens, safe SDK teardown |
| `api/registries/channel_registry.py` | adapter cache, invalidation, room warm-up |
| `trigger/sources/channel.py`, `trigger/channel_access.py` | the trigger source and its access check |

Triggering the outbound post: `_dispatch_to_channels` (`worker/yield_runtime.py`), awaited by `session/dispatch.py`.
Console: `web/src/features/platform/connections/ChannelsPage.tsx`.

## 5. Data model

**Provider config** is chosen by `provider` (never by shape): Slack `app_token` (`xapp-`), `bot_token` (`xoxb-`),
optional `signing_secret`; Telegram `bot_token`, `poll_timeout_seconds` (25); Discord `bot_token`, `enable_dms`. A token
rule accepts the served mask only so that an edit can restore it: a create refuses it, and an update restores first and
then validates (`check_channel_provider_secrets`), so a mask left over is 422 at `config.<name>` and nothing changes.

**Channel.** `(provider_id, external_id)` is unique, the platform must match the provider's, and `config` carries only
`chats: {enabled}` (`ChatConfig` forbids other keys).

**`ChannelEvent`** is the normalised inbound message (`NormalizedEventType`; `message.posted` and `command.invoked` are
used, `command.invoked` only from Telegram). Only Discord fills `sender.roles`. `ProviderCapabilities` lists each
platform's supported events and prerequisites (Discord's message content intent, Telegram privacy mode off, Slack
scopes).

**`EventMatcher`** requires `event_type` and may filter surface, rooms, command, mention, sender roles or ids and a
`text_pattern` regex (omitted fields match anything). A save refuses a pattern over 1000 characters, with comment
groups, verbose mode, mid-pattern flags, group calls or fuzzy matching, that expands past 10,000, nests unbounded
repeats or does not compile. Each search has a time budget, one event has a total across
all triggers split by subscription owner, and a subscription over budget is skipped (`skipped_match_budget`); the
numbers are in `primer/common/user_regex.py`.

**Reply target** (on a subscription): `source_thread`, `source_room`, `none` (post nothing) or an explicit
`{channel_id, anchor, quiet}`. `dm_sender` is refused on every write (no adapter can post to a person), but a stored row
still loads and acts as `source_thread`.

## 6. Lifecycle

### A question goes out

1. The turn parks. **The prompt is awaited inside the turn, while the worker still holds the lease**, after the
   `YIELDED` record (and, for a mixed park, its `ToolCallTask` rows) and before the park columns are written.
2. It is best effort: an error is logged and the park carries on (a bad attachment is dropped; one node's bad metadata
   skips only its prompt). There is no timeout of its own, so a slow platform delays the release.
3. `ask_user` sends the prompt, choices and attachments; `_approval` sends only the arguments the tool's preview
   allowlist names, and the structured `tool_args` is that same scrubbed copy. The decision reads the real arguments
   from the park.
4. The dispatcher posts to the resolved binding, anchored where the binding says. A **shared** anchor (the workspace
   binding or an explicit target) takes every post except `ask_user`, which goes to the session's own thread so that
   sessions do not overwrite each other's row. An approval there is decided by its buttons; if the only binding then
   moves or goes, a later listener may not hear the old room.

### The final result

`post_session_final_result` posts the last turn's assistant text when a turn finished cleanly and the session is a
thread-mapped conversation or completed. A turn stopped at `max_tool_turns` posts a "stopped short" notice plus what it
had. No binding, or a `quiet` one, posts and reads nothing. The text is read from `messages.jsonl` in the session's real
workspace with a bound (split on `\n` only, since other Unicode breaks would cut a record), and the post is bounded
at 15 s: both run before the lease release, and a timed-out post may or
may not have arrived. There is no start acknowledgement, so a thread appears only when there is something to say.

Only the console draws the parts of an answer (`<Card>`, `<Table>` and the like). `plain_answer`
(`primer/common/answer_parts.py`) writes them as plain markdown in every prompt the dispatcher posts, except an
approval, which shows the call as it is, and in the final text read for a relay, a held webhook or a page run.

### A message comes in

`ChannelInboundRouter.route_event` hands the normalised event to `ChannelEventRouter.route_event`, which returns
`gate`, `steer`, `fired` or `ignored`:

1. **A correlated thread wins** and never reaches the rules. With an open gate the reply answers it and only the gate is
   cleared; otherwise it steers the session (`parallelism="queue"`). A mapping whose session is gone counts as new.
2. Otherwise every channel trigger of the provider (and room) fires; each subscription applies its matcher.
3. **One event at a time per conversation:** an in-process lock, and across processes a conditional insert
   (`claim_thread`). A process that loses the claim waits up to 30 s for the winner's session, then starts one.
4. The first session the fire starts or feeds maps the thread. Its outbound binding comes from `reply_target`; with
   none, only that session is bound, and an unthreaded room post is left to the workspace binding. The binding and
   `metadata["relay_every_turn"]` are written as two leaves with one `patch_if`, never a whole-document write. A
   non-interactive trigger binds `quiet`, and a quiet or silent binding gets no `relay_every_turn` mark. A fresh agent
   session whose answers will be posted carries the mark from its creation (`DispatchDeps.posts_answers`), as its first
   turn can be claimed before that write. A marked session is not unattended, so the finish check asks it as it asks
   anyone: on an unattended (autonomous) turn, and on any other turn once it has run a tool ([agents](agents.md)).

- **A room with `chats.enabled: false`** starts no session (`agent_fresh_session` and `graph_fresh_session` are dropped,
  `channel_events_skipped_total{reason="room_disabled"}`); appends, wake-ups and replies work. The check reads the
  stored row.
- **Slack and Discord** answer a thread reply through `_handle_text_reply` only when the row names an open question, so
  the reply carries the platform user; any other reply is routed as above. An approval waits for its buttons, so a text
  reply then steers.
- **Attachments** pass size and type limits, land in `media/<fire_id>/<filename>` in the session's workspace before the
  steer, and a voice note is also transcribed by the active speech provider.

`delete_session` clears the session's correlation rows first, so no mapping outlives its session.

### Edits and listening

A channel or provider edit publishes an id on the invalidation bus; each process compares its cached adapters with
storage, and a 30 s reconcile covers lost notices. **Only API processes listen**: they compete for the
`channel-listeners` lease (a single process holds it locally), and workers and followers build outbound-only clients on
demand. The owner warms rooms that can start sessions and rooms with a stored route back (a correlation, a workspace
binding, a session binding), retrying a failed start from 30 s up to 5 minutes. A disabled room is not heard after a
restart until something posts to it.

Teardown is careful because a half-closed SDK client can keep a connection: callbacks are drained before close, a
failed close keeps the provider held rather than opening a second connection, and a client that cannot be stopped is
quarantined until the process restarts. A Discord gateway start that does not finish is undone, so no session is left
running that nothing points at. Upgrading to several API replicas needs older inbound APIs drained first.

## 7. Persistence

`ChannelProvider`, `Channel` and `ChannelCorrelation` are ordinary rows; `Workspace.reply_binding` is a field on the
workspace (a stored `channel_association` is read into it), and a session's own binding is in
`WorkspaceSession.metadata`. The platform thread caches are lost on restart; only Slack can look a message up again,
so the correlation row is what survives.

## 8. Public surfaces

- `channel_providers` and `channels` CRUD. Deleting a provider with channels is 409.
- `PUT` and `DELETE /v1/workspaces/{id}/reply_binding`.
- Channel triggers and their subscriptions (`event_matcher`, `reply_target`) on `/v1/triggers/{id}/subscriptions`.
- `system` tools: channel and provider CRUD, `set_reply_binding` / `clear_reply_binding` (full on the workspace; asked
  before the channel is looked up), `create_channel_binding` / `list_channel_bindings` / `delete_channel_binding`
  (full on the action's target workspace; who a binding runs as is in [triggers](triggers.md) section 9).
  `subscribe_to_channel_event` waits for a matching event.
- No route exposes `verify()`, and nothing retracts a prompt's buttons after it is resolved.

## 9. Internal contracts

- **Access.** A channel is an owned row: read to see it or to bind a trigger on it, full to edit, owner to delete. A
  channel trigger carries the channel's content, so saving or binding one needs `read` on its channel
  (`require_channel_trigger_access`; a provider-wide one is admin only), checked at save, not at fire. Using a channel
  also needs use of its provider. Anything not readable answers as missing ([access control](../architecture/access-control.md)).
- **A reply names its gate.** Providers repeat `tool_call_id` across rounds, so buttons and question rows carry the
  `gate_id` (Telegram hashes it into the tag). A reply for a replaced gate is refused and the clicker is told. Telegram's
  tag cache is in memory, so after a restart an old button says it expired.
- **Restricted gates are not decided from a channel**: a platform user maps to no Primer account
  (`ChannelInbox.handle_response`, the same `may_decide` as REST). They are decided in the console.
- **A reply leaves a durable wake** (`session.wake`) as well as the bus publish, so a lost notification does not strand
  the park.
- **Choices** are parsed by the inbox into the same object REST validates; a reply that is no answer leaves the question
  open and says so.

## 10. Testing patterns

`NullChannelAdapter` records what would be posted; `clear_factories_for_tests` resets the registry. Suites are under
`tests/channel/` (per platform offline, routing, thread replies through the real handlers) and `tests/e2e/` journeys.
Live platform smokes in `tests/integration/` skip without credentials. The
[channel onboarding runbook](../../wiki/runbooks/onboard-a-channel.md) lists what proves a setup works.

## 11. Historical decisions

- **One workspace field, not an association entity**: the binding implies every gate is forwarded.
- **Every inbound message is an event.** A rule pre-pass would drop the first message of a new thread.
- **The trigger system is the inbound router**, so matching and `reply_target` are the only additions to a fire.
- **The prompt is sent on the lease-holding turn** so delivery is attempted before the lease drops.
- **A DM is its own thread**, else every message would start a session.
