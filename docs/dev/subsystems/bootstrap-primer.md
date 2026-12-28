# Bootstrap and the seeded Primer

## 1. Purpose

A fresh install is useless until it knows which model to use. First run collects the minimum through a short wizard (one LLM provider, one model profile), and every boot afterwards repairs what is missing from the seeded world: the default workspace, the `primer` agent and the system collection. The aim is that a new user's first action is talking to an agent, not filling in forms.

## 2. Conceptual model

There are **two** seeding mechanisms; do not conflate them.

- **`BootstrapRunner`** (`primer/bootstrap/runner.py`) creates the reserved provider rows. The local workspace provider and template, and on Postgres the pgvector store, are created once, under the `bootstrap_completed_at` marker (the pgvector row follows the app's database settings at every boot); the huggingface embedder, cross-encoder and lance store are checked at every boot, so installing an extra creates its row. The API refuses to delete a reserved row. A failed step leaves the marker unset (`primer init --force` retries); a lost create race is a skip.
- **The ensure pass** (`primer/bootstrap/seed.py::run_ensure_pass`) ignores the marker and runs at every startup and on `POST /v1/setup/seed`. It creates what is absent and **never overwrites a row a person edited** (the two system event subscriptions are the exception: their config is reset, their paused switch kept). A failing step is logged and the others still run.

```mermaid
flowchart TD
    Boot[Process start] --> Runner[BootstrapRunner, reserved providers]
    Runner --> Ensure[Ensure pass, every start]
    Wizard[Setup wizard] -->|POST /v1/setup/seed| Ensure
    Ensure --> P[default approval policies]
    Ensure --> A[the seeded primer agent]
    Ensure --> E[system event subscriptions]
    Ensure --> W[default workspace]
    W --> M[prime's agents.md, only when absent]
    Ensure --> C[system collection]
```

**Setup completeness is derived, never stamped.** `evaluate_setup_state` probes storage and returns what is missing (`llm_provider`, `model_profile`, `default_workspace`, `primer_agent`, `system_collection`). A stored flag would outlive a deleted row. Deleting `primer` is allowed; a restart or `/setup/seed` brings it back.

## 3. Architecture patterns implemented

- **Fixed ids** (`primer`, `system`), so "does it exist" is a `get`. The default workspace is the exception: its id is recorded in system state.
- **Approval by policy row.** The gated tools get a seeded `ToolApprovalPolicy`, disabled, so an operator can turn a gate on; no gate is coded into a tool.
- **Reserved internal toolsets** (`crud`) resolve without a storage row.

## 4. Code layout

| Path | Role |
|---|---|
| `primer/bootstrap/defaults.py` | Reserved ids |
| `primer/bootstrap/runner.py`, `seed.py` | First-boot providers; the ensure pass |
| `primer/bootstrap/prime.py`, `prime_agents.md` | The default workspace, the main session, the shipped `agents.md` |
| `primer/bootstrap/primer_defaults.py` | The seeded primer: tools, prompt, soft compaction at 0.8 |
| `primer/bootstrap/setup_state.py` | The derived setup predicate |
| `primer/toolset/crud.py`, `admin_gates.py` | The `crud` toolset and the default gates |
| `primer/api/routers/setup.py` | `/v1/setup/seed`, `reset_agents`, `reset_prime_instructions` |
| `web/src/features/auth/` | Setup wizard, gate, waiting screen |

## 5. Data model

`SystemState.default_agent_id` (set to `primer`; a session create without a binding uses it) and `SystemState.default_workspace_id` (the install-wide default, the first admin's). Each other full user's default is `User.default_workspace_id`. Neither workspace can be deleted (`reserved_workspace`).

**The default workspace id.** Never compare against a literal id: call `resolve_default_workspace_id` (`prime.py`), which answers the caller's own default, else the recorded id, else the legacy `primer` row's id. A test fails if other modules name those constants. The ensure step decides it in this order:

1. The recorded id wins; a missing row is re-created under it.
2. Else an existing `primer` workspace is **adopted**: its id is kept (sessions and files are keyed by it), renamed `prime` once with a `patch_if` on the old name (the probe task writes the same row), and recorded.
3. Else a fresh install creates `prime` from `default_workspace_template` (`local-default` when unset).

The id is recorded **before** the workspace is built, so the delete guard can always name it; a pass that dies leaves an id with no row, which the next pass creates.

**Only one process builds it.** A `SeedMarker` row claims the create, so an API and a worker booting together cannot build in one directory. A claim older than 10 minutes is taken over with one guarded write, a release only deletes its own stamp, and a boot that loses the claim retries every 30 s in the background until the row exists or the claim goes stale.

**Default approval policies** are rows with ids `tool-approval-policy-<toolset>-<tool>`, created `enabled=False` with a `required` gate, one per tool of `DEFAULT_GATED_TOOLS`. None is added for a tool that already has an operator's own row, because two rows would be a duplicate the gate settles as unconditional and admin-only. The set covers:

- the `crud` writes and their twins in the `system` and `trigger` toolsets, so every door to the same write is gated;
- admin-tier writes (`admin_gates.py`), decided by an admin only: approval policy writes, toolset writes that run code on the host (a Rego allowlist lets only http, sse and internal toolsets through), internal-collections writes and diagnostics writes;
- generated route tools that mutate.

The gates bind model-initiated calls only; the REST routes write at once.

**The seeded primer** is an ordinary `Agent` row, public and owned by no one, so every user can run it as themselves. Its `model.profile_id` comes from the default profile at creation and is kept after that. It holds the core kit (`primer/toolset/core_kit.py`) plus discovery, messaging, workspace file and web tools; everything else is reached through `call_tool`. The definition is pinned by a digest and a prompt-contract test, so a change reaches fresh installs only unless a data migration (50 or later) moves the rows still unedited.

## 6. Lifecycle

At boot: storage and migrations, `run_first_boot_bootstrap`, `ensure_admin_exists`, the reserved toolsets, then the ensure pass, then serving. A worker-only process leaves the system collection alone, so a reduced tool catalogue never replaces the wiki. The pass and `/setup/seed` build the collection over every built-in toolset (`builtin_toolset_providers`); one that cannot be built is logged and skipped.

Agent seeding needs a model profile; until one exists the pass reports `skipped=["primer"]`, and the wizard calls `/setup/seed` when it finishes.

**The first profile is published.** When the roster is first written, `publish_default_profile` makes the profile and its providers public, only while no admin has shared them, so a new user's session can run. Later profiles stay private.

**Prime's `agents.md`.** The shipped text is the management instructions for prime (it is in every prime agent's context, so a test caps its size and checks every tool and wiki path it names). A boot writes it **only if neither `agents.md` nor `AGENTS.md` exists** (the loader ignores `AGENTS.md` once `agents.md` is there). Only not-found means absent; a failed or slow check (10 s each to reach the workspace and to write) writes nothing and the next boot retries. A deleted file comes back; empty the file to run without instructions. The check and write are two steps, so an edit made in that gap can be lost.

**Main session.** `POST /v1/workspaces/{id}/main_session` returns the caller's own open session bound to `primer`, or creates one named `main` as the caller (201, else 200), so it runs at the caller's rank. The id `sess-<workspace>-main-<n>` is the claim, so concurrent calls make one. An ended or deleted main is replaced.

**The console** gate is: sign in, forced password change, restricted screen, then setup (admins get the wizard, others a waiting screen), then the app. It keys on the derived state, and an admin may skip the wizard. The wizard offers every provider type but `openresponses`, and saves provider `llm-<type>` and model profile `default`. An agent runtime is asked for its models **before** it is saved: one that cannot list them cannot run, so a refusal saves nothing. A model server is saved first and asked second, because it may serve a name it does not list. The wizard resumes at step 2 for a provider that has no profile, probing the **saved** provider (a stored secret is redacted on the wire). A 409 on the provider merges what was typed into the stored row. A 409 on the profile replaces the one an earlier run made, and leaves one made by hand as it is (the new one then gets a name from the server). Probe errors have URL credentials masked by the server.

## 7. Persistence

Everything is ordinary storage rows plus the `system_state` columns. The system collection's documents are in the content store, so they can be read and searched like any collection. Re-running the pass is the repair; there is no other marker.

## 8. Public surfaces

| Surface | Behaviour |
|---|---|
| `GET /v1/auth/status` | `setup_complete`, `setup_missing` |
| `POST /v1/setup/seed` (admin) | Runs the ensure pass; returns `{created, skipped, errors, setup_complete, setup_missing}` |
| `POST /v1/setup/reset_agents` (admin) | Restores `description`, `system_prompt` and `tools` of `primer`, nothing else |
| `POST /v1/setup/reset_prime_instructions` (admin), `system__reset_prime_instructions` | Overwrites `agents.md` with the shipped bytes (no text or path from the caller); `shadows` says if an `AGENTS.md` is no longer read. Each step is bounded by 10 s (503); no default workspace is 404 |
| `POST /v1/workspaces/{id}/main_session` | Above |
| `crud` toolset | Create and update for agents, graphs and triggers, plus the python-toolset trio |

The reset tool is admin only, callable over MCP and ungated: it writes only the platform's own text, which any run with full access on prime can already overwrite. From a session outside prime it answers `forbidden`.

## 9. Internal contracts

- Ensure never overwrites a user edit; `reset_agents` and the prime reset are the only ways to restore shipped text.
- Agent seeding and the reset iterate `SEEDED_AGENT_FACTORIES`, never their own list.
- No seeded agent holds `crud` directly; construction goes through `call_tool`, where the per-tool gate applies at any rank.
- The system collection is regenerated at every pass: `this-install/` always, the wiki only when the version stamp allows ([knowledge](knowledge.md)).
- **Access** ([access control](../architecture/access-control.md)): the seeded primer belongs to no one and is public, and its runs act as the user running it; the system collection is public and write-protected. Each full user has a private default workspace, made at sign-in by `ensure_user_default_workspace` under a per-user lock (`primer/api/user_default.py`; a failure never fails the sign-in). The first admin takes over the install-wide one if it has no owner; a restricted user gets none until promoted.

## 10. Testing patterns

The ensure functions run against a fake storage with a stub workspace registry (so no test there asserts a session). Collection tests use real SQLite. Prime's file is tested against a stub handle and a real local workspace. `web/src/features/auth/AuthGate.test.tsx` covers the gate and `SetupWizard.save.test.tsx` what the wizard posts.

## 11. Historical decisions

- **The seeded primer is user-editable**: an operator who cannot tune it would replace it. Drift is contained by the regenerated collection and `reset_agents`.
- **The wizard collects two things**, a provider and a model profile, because every extra first-run field is a reason to give up. The profile's context window and reasoning are shown with a value already filled in, since a wrong window fails later and out of sight.
- **The specialist agents were retired**; large or parallel work is a primer session seeded with a runbook, or a graph, and every agent reaches capabilities through the wiki and `call_tool`.
- **A seeded definition changes only with a data migration**, which moves only rows whose description, prompt and tools still equal the previous definition and leaves edited rows.
- **An existing install keeps its workspace id**, because its sessions, files and Kubernetes objects are keyed by it.
