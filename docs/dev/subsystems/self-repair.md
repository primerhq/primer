# Self-repair

## 1. Purpose

Self-repair is the loop that lets the primer agent diagnose and repair the
running primer installation itself. When the agent meets an unexpected
platform error in its own work, or a person asks it to, it reads the process's
recent logs, finished spans and in-process metrics (no file, no collector),
states the root cause with its evidence, reproduces and verifies a fix in an
ordinary workspace, applies the verified diff to the installed package with a
rollback, restarts itself, and sends the fix upstream as a pull request, an
issue or a prefilled link, whichever the operator's stored remote-action
preference allows. The design rationale and decision trail live in the spec
`docs/superpowers/specs/2026-12-07-self-repair-design.md` (section 5 the
design, 8 the decisions, 10 the builder-check amendments; Version 1.1), the
same reference the module docstrings carry.

## 2. Conceptual model

The loop is runbook-driven. The primer agent's identity prompt carries one
sentence (see 8): on an unexpected platform error in its own work, follow the
diagnose-and-repair runbook page in the platform wiki before retrying or
giving up. The runbook's steps are the installation facts; the logs, traces
and metrics around the failure; the session's turn log; a stated root cause
with its evidence; and the stop rule, because when the cause is configuration
or the environment the repair is a change request, not a code patch, and the
runbook says what to change instead. Otherwise the agent reproduces the
failure and verifies the fix in an ordinary workspace (a clone at the ref the
installation facts report, installed with its test dependencies, a failing
test, the fix, that test plus the tests of the touched modules) and exports
the fix as a unified diff of the package files. The diff touches the installed
package only with a verification record, the process restarts itself, and the
loop checks health and re-runs the failing operation. The remote step then
follows the stored preference: `ask` (the default; ask the person once and
store the answer, never asking again unless the operator resets it),
`fork_pull_request`, `issue` or `none`.

The agent reaches the loop's tools under its own admin role through
`system__call_tool`. The `diagnostics` toolset is deliberately not listed on
the primer agent, so its tool schemas stay out of every primer request (spec
5.7, amended in the build), and an admin may give the tools to other agents.
Session history needs no new tool: the runbook points at the existing session
and graph turn-log and message tools.

## 3. Architecture patterns implemented

- **The singleton pattern.** The remote-action preference is one row at the
  reserved id `_self_repair_preference` (`SelfRepairPreference`,
  `primer/model/self_repair.py`), the same shape as the `ActiveWebSearchConfig`
  singleton: bootstrap creates it at startup (default `ask`), the route reads
  and replaces it, and a missing row is a 503 `subsystem_not_bootstrapped`,
  never a lazy create.
- **The route-as-tool pattern.** The five REST routes declare their
  agent-facing surface with `@route_tool` (see 8): the three agent-reachable
  operations are curated onto the `diagnostics` tools, so an admin agent
  calls the same checks and refusals the HTTP surface uses, and the two
  console-only operations stay skipped for the console's section. The route
  stays the behaviour owner either way.
- **Redaction at the seams.** Every string that leaves the process passes the
  span redaction's `redact_text` (`primer/observability/span_redaction.py`):
  the buffered log messages and exception texts (capped at 8,192 characters
  per stored string), the stored span attributes (every finished span crosses
  the `RedactingSpanExporter` once, the same wrapper the OTLP exporter is
  behind), and the pull request and issue titles and bodies. A value the
  masker cannot handle is replaced, never exported.
- **The config block.** `SelfRepairConfig` (`primer/api/config.py`, under
  `AppConfig.self_repair`) holds the upstream repository (default
  `primerhq/primer`) and the two buffer sizes (5,000 log records, 2,000
  spans), configurable as
  `PRIMER_SELF_REPAIR__UPSTREAM_REPO`,
  `PRIMER_SELF_REPAIR__LOG_BUFFER_RECORDS` and
  `PRIMER_SELF_REPAIR__SPAN_BUFFER_SPANS`.
- **The seeded-agent migration pattern.** Existing installs get the new
  prompt sentence through migration 41 in the established pattern (migrations
  11, 15, 30, 34, 38, 40): a stored `primer` row that still equals the
  build-before-this definition (frozen verbatim as `SEEDED_AGENTS_V6`) is
  re-stamped to the current one under migration 34's description-preserving
  guarded write, and an edited row is left alone with an INFO line.

## 4. Code layout

- `primer/diagnostics/` - the subsystem. `installation.py`
  (`installation_facts`, the `data_dir` rule, `copy_installation`, the
  installed-code copy into a sandbox clone), `patches.py` (`PatchStore`:
  `apply`, `revert`, `list`, `mark_stale`, and the containment, writability
  and verification checks), `restart.py` (`request_restart`,
  `last_restart`, `install_restart_signal_handler`, the journal; the two
  server entry points, `primer/cli.py` and `primer/api/__main__.py`, install
  the handler before `uvicorn.run`), `github.py` (`github_status`,
  `open_pull_request`, `open_issue`, `issue_link`).
- `primer/observability/log_buffer.py` and `primer/observability/span_buffer.py`
  - the two in-memory ring buffers (also documented in
  [observability](../architecture/observability.md)), the
  `current_session_id` context variable, the `current_session` context
  manager and the `SessionIdFilter` that stamps it onto records.
- `primer/model/self_repair.py` - `SelfRepairPreference` and the
  `RemoteAction` enum.
- `primer/api/routers/self_repair.py` - the admin-only router (see 8).
- `primer/api/config.py` - `SelfRepairConfig` under `AppConfig.self_repair`.
- `primer/api/_app_bootstrap.py` (`_bootstrap_self_repair`),
  `primer/api/_app_lifespan.py` (the patch store on
  `app.state.self_repair_patch_store` and the diagnostics toolset on
  `app.state.diagnostics_toolset`) and
  `primer/api/_app_lifespan_phases.py` (`mark_self_repair_patches_stale`) -
  the boot wiring.
- `primer/storage/migrations/m041_primer_diagnose_and_repair.py` - migration
  41, re-stamping the stored primer row.
- `primer/bootstrap/primer_defaults.py` (the prompt sentence) and
  `primer/bootstrap/seeded_agents_v1.py` (the `SEEDED_AGENTS_V6` freeze).
- `primer/worker/pool.py` - the `current_session` context around a session
  turn and its resume handlers.
- `primer/common/log.py` (`configure_logging` installs the buffer handler and
  the filter) and `primer/observability/tracing.py` (`setup` adds the span
  buffer).
- `primer/toolset/diagnostics/` - the diagnostics toolset (the fourteen
  admin-only tools, their schemas and handlers; the seven write tools join
  `DIAGNOSTICS_WRITES` in `primer/toolset/admin_gates.py`), and
  `primer/toolset/tool_docs/diagnostics.py` - its fourteen ToolDocs entries.
- `ui/components/console/nv-system.jsx` - the console's Self-repair section
  (`NV_SysSelfRepair`), its palette verb in `nv-shell.jsx`, and the
  `selfrepair` view in the shell-url grammar and the shell manifest.

## 5. Data model

`SelfRepairPreference` (identifiable; `primer/model/self_repair.py`): the
singleton row at id `_self_repair_preference`. `remote_action` is a
`RemoteAction`, one of `ask` (the default), `fork_pull_request`, `issue`,
`none`.

`PatchRecord` (pydantic; `primer/diagnostics/patches.py`): one applied patch.
`id` (uuid4 hex), `created_at`, `version` (the primer version at apply time,
stamped from `installed_version` in `installation.py`, the single source;
`unknown` when the distribution metadata is absent), `files` (a list of
`PatchedFile`: `path` relative to the package root, `sha256_before` and
`sha256_after`, with `sha256_before` `None` when the patch created the
file), `verification` (`workspace_id`, `command`, `result`; all three
required non-blank), `session_id` (the session that applied it, or `None`),
and `state`, one of `live`, `stale`, `reverted`.

The patch store keeps one directory per patch under
`<data dir>/self-repair/patches/<patch id>/`: a `manifest.json` (the
`PatchRecord`) and an `originals/` tree holding the pre-patch bytes of every
file the diff touches. The restart journal is one JSON line per requested
restart (`requested_at`, `reason`, `pid`) under
`<data dir>/self-repair/restarts.jsonl`; `RestartTicket` (`requested_at`,
`reason`, `pid`) is the in-process record, and `last_restart` is the most
recent request of the running process.

`InstallationFacts` (pydantic; `primer/diagnostics/installation.py`):
`version`, `python`, `shape` (`docker`, `pip` or `source`), `package_root`,
`git_commit` and `git_dirty` (a source checkout only), `upstream_repo`,
`clone_ref` (the release tag `v<version>` for a release, else the commit when
known), `log_destination` (stdout or the `log_file` path), `tracing_export`
(the OTLP endpoint or `None`), `metrics_path` (`/metrics`, or `disabled`),
`storage_kind` (the provider kind, never a connection string) and `data_dir`.

The buffered log record is a dict with `timestamp` (epoch seconds), `level`
(the level name), `logger`, `message` (redacted and capped), `session_id` and
`trace_id` (the correlation attributes already on the record, or `None`), and
`exception` (redacted and capped) when the record carried one. The buffered
span is a dict with `trace_id` and `span_id` (hex, as in the log correlation
attributes), `parent_id` (hex or `None`), `name`, `status` (the status code
name or `None`), `start` and `end` (epoch microseconds) and `attributes`.

## 6. Lifecycle

**Boot.** `configure_logging` installs the `LogBuffer` handler on the root
logger with the `SessionIdFilter` (the import is lazy inside the function,
because the buffer's redaction lives in `primer.observability`, which imports
the logging module back), so every record the process logs lands in the
buffer. `tracing.setup` adds a `SimpleSpanProcessor` over the
`RedactingSpanExporter`-wrapped `SpanBuffer` after the OTLP block, so the
span buffer runs whether or not an OTLP endpoint is configured. The boot
then marks the recorded patches stale against the running version, right
after the data migrations, and the lifespan bootstraps the preference
singleton, builds the `PatchStore` on
`app.state.self_repair_patch_store`, and builds the `diagnostics` toolset
on that store and the config (set on `app.state.diagnostics_toolset` and
the provider registry).

**Turn.** The worker pool wraps a session turn and its resume handlers in
the `current_session(session_id)` context, and the filter stamps
`record.session_id` from the context variable when a record has none, so the
buffer's session filter finds a session's records even when the call site did
not pass the id.

**Apply and revert.** A patch applies all or nothing under a process-wide
lock: the verification is checked, every path is contained and writable,
`git apply --check` runs, the originals are backed up, and only then does
`git apply` run; a failure at any point leaves nothing half-written (a
failed apply removes the patch directory it created). Revert restores the
originals when every file still holds the patched bytes (the sha256
contract), removes a file the patch created (and the directories the patch
created for it, up to the package root), and marks the record `reverted`.

**Restart.** The two server entry points install
`install_restart_signal_handler` before `uvicorn.run`, and
`request_restart(reason)` returns the ticket before any signal is sent,
appends the journal line, and sends the process itself `SIGTERM` after a
short delay. The server's own graceful shutdown path (stop taking new work,
let in-flight calls finish up to the bound, run the lifespan shutdown) then
completes, uvicorn restores the handler it saved at serve start and
re-raises the captured signal, and that handler re-executes the same
interpreter and arguments with `os.execv`, so the PID and the container stay
and sessions resume through the existing leases; the `atexit` hook re-execs
the same way and stays the fallback for the exit paths that never go through
the signal. A plain shutdown (an operator stop, a crash that still lets the
interpreter exit) leaves the flag unset and the process ends. A request
while one is pending returns the pending ticket and appends no second line.

**Upgrade.** At boot, a patch whose recorded version differs from the
running version is marked `stale` (listed as history, never reapplied as if
current); a patch of the running version stays live, and a boot without a
patch store does nothing. A distribution-less source checkout (running
version `unknown`) keeps its patch live, the same fallback the record writes
at apply time. Migration 41 re-stamps the stored primer row to the
diagnose-and-repair definition when an install upgrades through it.

## 7. Persistence

The two buffers are in memory only: bounded deques (5,000 records and 2,000
spans by default, configurable), redacted and capped, dropped on process
exit. They are recent state for the diagnosis loop, not history; the durable
history is the log file (when `log_file` is set) and the session and graph
turn logs.

The patch store and the restart journal live under the installation's data
directory, which `installation.data_dir` resolves by one rule: the directory
of the SQLite file when storage is SQLite (a config without a `db` block
defaults to the bootstrap's embedded SQLite at `~/.primer/db/data.sqlite`),
else the image's data volume (`/app/data`) when it exists and is writable,
else `~/.primer`. An edit to the installed files survives a restart and
`docker restart`, but not a container recreate, an image upgrade or a pip
reinstall. The journal is the durable witness of a requested restart: the
ticket itself only lives in the process that made it.

The preference row persists through the generic `Storage[T]` interface with
no special semantics.

## 8. Public surfaces

REST (`primer/api/routers/self_repair.py`, one admin-only router mounted
under `/v1`):

- `GET /v1/self_repair/preference` - the remote-action singleton; 503
  `subsystem_not_bootstrapped` when the row is missing (bootstrap creates
  it, the route never does).
- `PUT /v1/self_repair/preference` - replaces the singleton; the enum field
  makes an unknown action a 422.
- `GET /v1/self_repair/patches` - the patches applied to the installed code,
  newest first; 503 when the patch store is missing from `app.state`.
- `POST /v1/self_repair/patches/{patch_id}/revert` - reverts one patch. The
  store's refusals map onto their RFC 7807 shapes: an unknown id is 404
  `unknown_patch_id`, a file changed since the apply is 409 `patch_conflict`
  (with the changed list), a patch that is not live is 409 `patch_not_live`,
  and any other refusal is 422 `patch_refused`.
- `GET /v1/self_repair/status` - the installation summary without secrets
  (`InstallationFacts`) and the last requested restart (the ticket, or null).

The routes restamp the agent-facing surface (the Tools Universal restamp):
the three agent-reachable operations are curated onto the `diagnostics`
tools instead of generating route tools - `GET /v1/self_repair/preference`
onto `diagnostics__remote_preference`, `PUT /v1/self_repair/preference`
onto `diagnostics__set_remote_preference`, and
`POST /v1/self_repair/patches/{patch_id}/revert` onto
`diagnostics__revert_patch` - while the two console-only operations
(`GET /v1/self_repair/patches` and `GET /v1/self_repair/status`) carry the
`console_only` skip; the console's Self-repair section keeps all five routes
for itself. The curated declarations are validated at boot (a curated id
that names no live tool is a ConfigError), so there is exactly one
agent-visible surface per operation and the `self_repair__*` route tools
are out of the catalogue.

The `diagnostics` toolset (`primer/toolset/diagnostics/tools.py`, built in
the lifespan on the app's patch store, the config, the storage provider and
the workspace registry). A fixed reserved toolset of fourteen tools, scoped
`diagnostics__<id>`; every tool needs the admin role (logs and traces
describe every user's work, reads included), and the seven read tools are
`read_only`:

- `installation` (no arguments) - the installation facts and the applied
  patches with their state.
- `logs` (`min_level`, `logger_prefix`, `contains`, `session_id`,
  `trace_id`, `since`, `limit` default 200 and capped at 1,000,
  `include_file`) - the in-memory log buffer with the spec 5.2 filters, and
  the matching older lines from the `log_file` when it is set (the buffer's
  oldest record bounds the scan, so the answer has no duplicates).
- `metrics` (`name_prefix`, `labels`, `limit`) - the in-process registry by
  name prefix and label match, with no HTTP round trip, so it works when
  `/metrics` is gated or private.
- `traces` (`trace_id`, `name_prefix`, `errors_only`, `since`, `limit`) -
  the finished spans of the span buffer.
- `apply_patch` (`diff`, `verification` with `workspace_id`, `command` and
  `result`) - applies the diff through the app's `PatchStore` (the same
  instance the routes and the boot marking use); the verification record is
  required and an empty one is refused, and the store's refusals answer
  `conflict`.
- `revert_patch` (`patch_id`) - reverts through the same store; an unknown
  patch id answers `not-found`, the other refusals `conflict`.
- `restart` (`reason`, required) - `request_restart` with `journal_dir`
  the config-derived data directory (the env-var guess stays the fallback).
- `github_status` (no arguments) - the login situation; never a token.
- `remote_preference` (no arguments) and `set_remote_preference`
  (`remote_action` one of `ask`, `fork_pull_request`, `issue`, `none`) - the
  preference singleton through the storage provider.
- `open_pull_request` (`diff`, `branch`, `title`, `body`) and `open_issue`
  (`title`, `body`) - the GitHub remote actions (see 9); `issue_link`
  (`title`, `body`) - the prefilled `issues/new` URL.
- `copy_installation` (`workspace_id`, `path` default `.`) - a write: it
  copies the installed package into a sandbox clone, over the clone's
  `primer/`, through the workspace registry's file API, so it works for
  local, Docker and Kubernetes workspaces and verification runs the exact
  installed code.

The seven write tools join the admin-gate list under `DIAGNOSTICS_WRITES`
in `primer/toolset/admin_gates.py`, each with a `required` approval gate on
a row stored disabled (spec 5.8: no tool is approval-gated by default, and
the turn parks for approval only when the operator has turned the gate on).
Every answer passes the redaction on the way out (the `_ok` helper runs the
payload through `redact_text`), the error answers use the curated error
vocabulary, and the GitHub module redacts its own stderr before it reaches
an answer. The toolset is not listed on the primer agent (spec 5.7, amended
in the build: listing all fourteen would put their schemas in every primer
request); the primer agent reaches it through `system__call_tool` (all
fourteen rank in; a run below admin is refused `forbidden`), and the
runbook's examples use that form. An admin may grant the scoped ids to
other agents.

Console (`ui/components/console/nv-system.jsx`; the surface below is the
merged panel). A Self-repair section under System settings, admin-only:
`NV_SysSelfRepair` (exported as `window.NV_SysSelfRepair`, mounted by
`NV_SysBody` for the `selfrepair` view) reads the preference, the patches
and the status through the three GET routes, and writes through the PUT and
the revert POST. The Remote preference section holds the stored action in a
select over the four `RemoteAction` values (a change PUTs and toasts) plus a
reset to `ask`; the Patches section lists the applied patches (state,
version, the changed files, the time, the session id when set) and offers
Revert on a live patch only, behind a confirm dialog (a refused revert's
toast carries the store's own sentence naming the changed file); the Last
restart section shows the reason and the time. The palette verb
`view.system.selfrepair` ("Open Self-repair") opens the view for an admin
only; the nav rail row is offered to an admin only (a non-admin's System
view still shows Profile only), and the view joins the shell-url grammar and
the shell manifest. A read that is stuck draws the server's own words and a
retry, per read.

Primer agent. The identity prompt (`PRIMER_IDENTITY_PROMPT_PART` in
`primer/bootstrap/primer_defaults.py`) carries one appended sentence,
shipped with migration 41 for existing installs: "On an unexpected platform
error in your own work, follow the runbooks/diagnose-and-repair wiki page
before you retry or give up." The wiki page is the agent-facing procedure,
written to the runbook conventions, and its toolset page documents the
fourteen tools.

## 9. Internal contracts

- **Verification before a patch.** `apply` refuses a diff whose verification
  record has a blank `workspace_id`, `command` or `result`: all three, not
  only an empty result. The record is what proved the fix in the workspace,
  and the store does not trust the runbook alone.
- **Containment.** Every path in the diff resolves inside the package root:
  no absolute paths, no drive letters, no `..` components, and no resolution
  outside the root (the `a/` and `b/` prefixes are stripped first, as git
  does). A diff that adds or changes a symlink (mode `120000`) is refused
  outright, because the containment check cannot see where a not-yet-existing
  link would point.
- **All or nothing.** `apply` and `revert` are serialized by one
  process-wide lock. A failing apply removes the patch directory it created,
  so a refused patch leaves no backup behind. Two primer processes on the
  same store are not a supported shape (the lock is per-process).
- **The revert sha256 contract.** `revert` restores the originals only when
  every file still holds the patched bytes (its `sha256_after`); a changed
  file is named in the refusal. A file the patch created
  (`sha256_before` `None`) is removed, and the empty directories the patch
  created for it are removed up to, not including, the package root (a
  second containment check).
- **Stale marking.** A live patch recorded against another version is flipped
  to `stale` at boot (`mark_stale`), never reapplied as if current; a patch
  of the running version stays live.
- **The restart ticket.** A pending request returns the pending ticket and
  appends no second journal line; the `atexit` re-exec runs only for a
  requested restart. The `restart` tool passes the config-derived data
  directory as the journal's home (`journal_dir=data_dir(config)`), and the
  `PRIMER_SQLITE_PATH` override (its parent directory) or `~/.primer/db`
  stays the fallback for callers that cannot.
- **Redaction and caps.** Buffered messages and exception texts are redacted
  with `redact_text` and capped at 8,192 characters. Pull request and issue
  titles and bodies pass `redact_text` before they leave the process. The
  issue link stays at most 8,000 characters percent-encoded, with a
  `(trimmed)` note appended to the body when it is cut.
- **Subprocess discipline.** Every `git` and `gh` call runs with prompts
  disabled (`GH_PROMPT_DISABLED=1`, `GIT_TERMINAL_PROMPT=0`) and a timeout
  (30 s for `gh` and fast git calls, 300 s for the fork clone), and a
  credential never enters an argv: when `gh` is not logged in, the stored
  git credential goes through the GitHub API (reusing
  `primer/knowledge/git_forge.py`) and stays in the `Authorization` header
  only.
- **The installed-code copy.** `copy_installation` replaces the clone's
  `primer/` with an exact copy of the installed package (code and data),
  skipping `__pycache__` directories, `*.pyc` files and symlinked sources,
  and refuses when the target is a symlink or resolves outside the clone.
  The runbook says the tests come from the cloned ref while the code under
  test is the installed code.

## 10. Testing patterns

- `tests/diagnostics/` covers the store and its refusals.
  `test_installation.py`: the facts, the `data_dir` rule, and the
  installed-code copy with its symlink and escape refusals.
  `test_patches.py`: apply, the containment and writability refusals,
  revert's sha256 contract, stale marking, and the all-or-nothing cleanup.
  `test_restart.py`: the ticket, the journal, and the pending-request rule.
  `test_github.py`: the status booleans, the pull request and issue paths
  against a local fork, and the issue link's trim and note.
- `tests/observability/test_log_buffer.py` and
  `tests/observability/test_span_buffer.py` cover the two buffers: the
  keeps-last-n behaviour, every filter, the 8,192-character cap, a planted
  credential coming back masked, and the process-wide singletons (a `maxlen`
  given after creation is ignored, so reconfiguring never drops buffered
  records).
- `tests/api/test_self_repair_routes.py` covers the five routes: the
  preference round trip, the 422 on an unknown action, the patch list and
  revert, the refusal-to-problem mapping (404, 409 with the changed list,
  409 not live, 422 refused), and the 503 when the store or the row is
  missing.
- `tests/api/test_config.py` pins the `SelfRepairConfig` defaults with the
  `PRIMER_SELF_REPAIR__*` vars cleared.
- `tests/toolset/test_diagnostics_toolset.py` covers the toolset: the
  descriptors (all admin, the exact read/write `read_only` split), the seven
  write gates, the buffer-backed tools against fixture buffers (the shared
  filters, the `include_file` redaction, the 1,000 limit cap), apply and
  revert against a real store on a fixture package (the verification
  refusal, the containment refusal, the unknown-id `not-found`), the
  `journal_dir` keyword of the restart, the GitHub paths against fakes, the
  copy into a fake workspace, and the `system__call_tool` door (an admin
  run reaches `diagnostics__installation`, a run below admin is refused
  `forbidden`, and `system__search_tools` finds the toolset).
- `tests/ui/test_self_repair_panel.py` covers the panel's three sections,
  its admin-only rail and palette verb, the revert confirm and the refusal
  toasts.
- The seeded-agent migration pins in `tests/storage/` move with it
  (`LATEST_VERSION` 40 to 41), as the seeded-agent migrations do.

## 11. Historical decisions

- **Diagnosis starts when the primer agent meets an unexpected error in its own work, or when asked; a background watcher that starts sessions on error events was rejected.** Why: the loop needs the agent's own context (the operation that failed, the session's records), and a watcher would start repair work nobody asked for. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **A fix is a unified diff applied with a backup, all or nothing; whole-file writes were rejected.** Why: the diff names exactly what changed, and the backup is the rollback; a whole-file write hides the change and leaves no safe undo. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **Restart is a graceful self re-exec of the same process (SIGTERM, the server's own shutdown path, `os.execv` on exit); exit-and-rely-on-a-supervisor was rejected.** Why: the quickstart's container has no restart policy, and the re-exec keeps the PID and the container while the existing leases resume the sessions. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **A patch is not reapplied after an upgrade; it is marked stale at boot.** Why: reapplying a diff onto new code is unsafe, so the record stays as visible history with its state instead. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **A patch changes this process's installation only; separate worker processes and replicas need their own apply.** Why: the store is per data directory and the lock is per process, so an apply's scope is exactly the process that ran it. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **The buffers are in memory with defaults of 5,000 log records and 2,000 spans, configurable, redacted and capped per stored string.** Why: the diagnosis loop needs the process's own recent state without a file or a collector, and one huge record must not be able to blow the buffer's memory (the 8,192-character cap). Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **All diagnostics tools need the admin role, reads included, and the write tools join the admin-gate list.** Why: logs and traces describe every user's work, and the gate lets an operator approve each write when approval gates are on. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **`apply_patch` refuses without a verification record, and the record's three fields (workspace id, command, result) are all required non-blank.** Why: trusting the runbook alone would let an unverified fix touch the installed code, and the tighter rule matches the spec's "the tool refuses an empty one" to the record it actually names. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **With no GitHub login the agent offers a prefilled issue link instead of doing nothing remote.** Why: the loop still ends with a usable artifact (the link with the root cause, the evidence and the diff prefilled) under the stored preference. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **The upstream repository defaults to `primerhq/primer` and is configurable.** Why: a self-hosted fork targets its own upstream, and the runbook's clone ref (the release tag, else the commit) comes from the same installation facts. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **The three agent-reachable self-repair routes are curated onto the `diagnostics` tools, and the two console-only routes carry the `console_only` skip, so the agent sees one surface per operation (the restamp of Task 7).** Why: a generated route tool and a curated tool would be two agent-visible names for one operation, and the diagnostics tools already carry the operation's full checks; the console keeps the five routes for its section, and the curated declarations validate at boot.
- **The diagnostics tools are not listed on the primer agent; primer reaches them through `system__call_tool` (amended in the build, lead's call).** Why: listing all fourteen would put their schemas in every primer request, and `system__call_tool` already runs tools outside an agent's list under the caller's role and the admin gates. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md (section 5.7, amended).
- **Existing installs get the prompt sentence through migration 41 in the seeded-agent pattern, with the build-before-this definition frozen as `SEEDED_AGENTS_V6` (amendment 10.1).** Why: an unedited stored row is re-stamped to the new definition while an edited one is left alone, and the frozen digest is what the "unedited" test compares against. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **Session correlation rides a `current_session_id` context variable and a logging filter, not a new record field (amendment 10.2).** Why: the turn runners already own the session id, and stamping the record from the context when it has none keeps the buffer's session filter working for call sites that never pass the id. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **Verification runs the exact installed code, through `copy_installation` over the clone's `primer/` (amendment 10.3).** Why: a test that runs the cloned ref's code proves the ref, not what is installed; the runbook says the tests come from that ref while the code under test is the installed code. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **A pull request never pushes from the workspace; the server applies the exported diff to a temporary clone of the fork (amendment 10.4).** Why: non-local sandboxes then work, and the credential never enters a workspace. Spec: docs/superpowers/specs/2026-12-07-self-repair-design.md.
- **Minimal hand-written new-file diffs are rewritten before `git apply` (`_normalize_diff`).** Why: outside a git repository (the Docker and pip install shapes) `git apply` treats a bare `/dev/null` source header as a literal path and fails; the rewrite keeps the store working on every install shape.
- **Revert refusals beyond the plan's two (404 unknown id, 409 changed file) needed codes: a patch that is not live is 409 `patch_not_live` and any other refusal is 422 `patch_refused`.** Why: every store refusal reaches an operator through the route, and the RFC 7807 envelope needs an error name, not just a message.
- **`open_pull_request` and `open_issue` are async, and the fork-pending poll is ten one-second attempts.** Why: the API path reuses the async `open_github_pr` and opens `httpx` clients, and a real fork slower than the poll is a retryable refusal rather than a hang. shortcut: the poll bound is a guess; lengthen it when a fork is observed slower.
