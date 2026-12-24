# Contributing

This guide is the entry point for anyone adding a feature to Primer. It assumes
you have a clean checkout that boots zero-config (`uv run primer api` lands on
embedded SQLite at `~/.primer/db/data.sqlite` with auto-bootstrap). The
platform wiki is not in the repository: `uv sync` and `uv run` work without
it, but a server boot, the docs hygiene suite (`tests/docs`) and the unit
tests that read the wiki need `scripts/fetch_wiki.sh` first, and a standard
wheel build refuses to build without it, or without a built console
(`pnpm build` in `web/`; editable installs need no Node). Read the
architecture docs in the order below, then satisfy the five-track completeness
checklist for any feature-bearing change.

## 1. Required reading order

Read the architecture docs in this order before contributing. Each one builds on
the layer beneath it, so the sequence matters more than the alphabetical order on
disk.

1. [Storage](architecture/storage.md) - the backend-agnostic `StorageProvider` /
   `Storage[T]` contract, the predicate language, the `Q[ModelT]` builder, and the
   lazy per-model table rule every persisted entity rides on.
2. [REST API](architecture/rest-api.md) - the `create_app` factory, middleware
   order, the RFC 7807 `ProblemDetails` envelope, `make_crud_router`, and the
   cookie-plus-bearer auth model.
3. [Auto-Bootstrap](architecture/auto-bootstrap.md) - the first-run provisioning
   seam, the reserved-id rows, and the router-layer protections that keep them
   immutable.
4. [Observability](architecture/observability.md) - tracing, the dedicated
   Prometheus registry, log correlation, and the turn-log writer family.
5. [Claim Machine](architecture/claim-machine.md) - the polymorphic `ClaimEngine`,
   the shared `leases` table, and the per-kind `ClaimAdapter` contract.
6. [Worker System](architecture/worker-system.md) - the three coordination ABCs
   (`Scheduler`, `ClaimEngine`, `Coordinator`), the `WorkerPool` dispatch loop, and
   the leader-elected background tasks.
7. [Provider Pattern](architecture/provider-pattern.md) - the ABC-plus-adapter
   shape shared across LLMs, embedders, cross-encoders, toolsets, vector stores,
   web search, and channels, plus the per-row registries.

After those, jump to the relevant subsystem doc under
[docs/dev/subsystems/](subsystems/) for the feature you are touching (for example
`subsystems/sessions.md`, `subsystems/knowledge.md`,
`subsystems/triggers.md`, `subsystems/channels.md`, `subsystems/ui-pages.md`).

## 2. Completeness checklist

Every feature-bearing contribution must satisfy these five tracks. A track that
genuinely does not apply must be marked "not applicable" in the PR description with
a one-line reason; it may not simply be omitted.

### Backend

- Declare the dependency tier: any new third-party dependency is either
  justified as core in [modularity](subsystems/modularity.md) or gated behind an
  extra with a `require_extra` guard and a capabilities row.
- Define the persisted shape as Pydantic models in `primer/model/` (an
  `Identifiable` subclass for anything stored).
- Honour the storage migration rules: per-model tables are created lazily on first
  handle use, serialisation goes through `dump_for_storage` so `SecretStr` fields
  round-trip as plaintext, and there is no Alembic step to add. New columns on the
  `system_state` singleton follow the existing additive shim.
- Wire the service or registry: add the per-model `Storage[T]` dependency in
  `primer/api/deps.py`, and for adapter-backed families add the factory branch and
  registry entry per the provider-pattern doc.
- Add REST routes under `primer/api/routers/` following the rest-api conventions:
  prefer `make_crud_router` and its declarative knobs (`scope_field`,
  `managed_by_field`, `references`, `cdc_kind`) over hand-rolled guards; mount under
  `_mount_routers` with `dependencies=[Depends(require_auth)]`; declare error
  responses with `common_responses(...)`.
- Return `ProblemDetails` for every error path. Raise `PrimerError` subclasses and
  let the registered handlers render the RFC 7807 envelope; never hand-build an ad
  hoc error body.
- Add observability hooks: `logger.exception` on `except` arms, metrics for
  latency-sensitive operations (bind new metrics to the dedicated registry and
  mirror them in `reset_for_test()`), and turn-log events at session and graph
  boundaries through `safe_append`.

### Frontend

- Add the page component under `ui/components/` and export it on `window`.
- Add its overlay name to `SH_OVERLAYS` in `ui/foundation/shell-url.js` and a mount
  for it in `NV_OVERLAY_MOUNTS` in `ui/components/console/nv-overlays.jsx`.
- Register its palette/pointer verb (a verb-noun, Title Case label, linted by
  `SH_lintVerbLabel` in `ui/foundation/shell-verbs.js`) in the verb registry of
  `ui/components/console/nv-shell.jsx`; an overlay no verb opens is one a user
  cannot find, and the dual-render guard
  (`tests/ui/test_shell_dual_render_guard.py`) fails on it.
- Provide a mobile adaptation via `useViewport`.
- Render loading, error, and empty states for every `useResource`.
- Wire user feedback through `pushToast`.
- Confirm the page renders clean under `PRIMER_USER_DOCS_STRICT=1`.

### MCP tools

- Define the tool in the correct toolset under `primer/toolset/` with a complete
  `args_schema` and a documented result envelope.
- Register the toolset for internal-collection ingestion in the
  `primer/api/app.py` lifespan bootstrap.
- Verify the tool description is visible at
  `GET /v1/collections/<internal-id>/indexed_documents` after bootstrap.
- Verify the tool is callable via `POST /v1/mcp`.
- If the change adds no new operation, mark this track "not applicable" with the
  reason.

### Tests

- Unit tests for new Pydantic models or pure-function helpers.
- Router tests for new REST routes hitting the in-memory storage; `tests/conftest.py`
  provides `_FakeStorageProvider` / `_InMemoryStorage`, and `tests/api/conftest.py`
  provides the `app` and `client` fixtures.
- Component-render tests for new React components that have conditional rendering.
- Browser journeys whose `page.route` callbacks call `route.fetch()` should
  request `drained_routes`. Its finalizer waits for callbacks before the browser
  context is disposed, keeping late errors in the originating test. Append
  deliberately held routes to its yielded list and remove them when answered;
  cleanup aborts any remaining held requests before waiting. Do not suppress
  callback failures with a blanket `ignoreErrors` cleanup. Waiting is opt-in
  because other journeys intentionally leave intercepted requests pending.
- End-to-end tests for user-visible flows under `tests/ui_e2e/` or `tests/e2e/`.
  The e2e and browser bringup scripts (`scripts/e2e/bringup.sh`,
  `scripts/e2e/ui-bringup.sh`) pin `PRIMER_HOME_DIR` to `tests/.e2e/home`, so local
  e2e and browser runs never touch the owner's `~/.primer`.
- The narrowed sweep stays green:

  ```bash
  uv run pytest tests/ -q --ignore=tests/distributed --ignore=tests/ui_e2e --ignore=tests/e2e --ignore=tests/integration --ignore=tests/docs
  ```

  `tests/docs/` runs once through `make docs-hygiene` (and in CI's dedicated
  docs step), so the narrowed sweep excludes it instead of executing the same
  assertions twice. Local `make cov` seeds coverage in docs and appends the
  narrowed sweep. CI runs docs once alongside four independent unit shards,
  then combines all five raw coverage databases before enforcing the same
  80% gate in the required `test` job. `postgres`, `core-install`,
  `linux-sandbox` (the workspace sandbox suites and a joined machine's local
  workspaces with bubblewrap installed, which the unit shards do not have) and
  `macos-sandbox` (the workspace and python-runner confinement suites, on a
  macOS runner since sandbox-exec has no Linux equivalent) remain separate.
  The e2e live-server lane is now three parallel whole-file shards
  on the same shard plugin (its own `e2e_module_timings.json` baseline; the
  W7 lifecycle files are pinned to shard 0 so their evidence steps colocate
  with the tests), gated by an `e2e (live server)` aggregate that needs all
  three and proves their union, preserving the required check name. The
  ui-e2e Playwright lane is sharded the same way (three whole-file shards,
  its own `ui_e2e_module_timings.json` baseline), gated by a `ui-e2e
  (Playwright)` aggregate that proves their union and preserves the check
  name.

  [The shard plugin](../../scripts/tests/ci_shards.py) runs after normal
  pytest marker/keyword selection. Each worker collects the same narrowed
  suite, then selects whole modules using measured duration, longest first,
  with stable module-path and shard-index tie breaks. New modules always
  participate (a ten-second minimum estimate); growing measured modules scale
  their cost by item count. Tests and parameter IDs are never listed by hand.
  The four shard reports must agree on the complete collection's count and
  digest, and their selected node IDs must form a disjoint, complete union
  with no module split across shards. Coverage is combined only after those
  checks, successful producer jobs, the exact five artifacts and all raw
  databases have been verified. Failed, skipped, cancelled or missing inputs
  cannot produce a green `test` check.

  Each run retains `ci-coverage-docs` and `ci-coverage-unit-0` through `-3`
  artifacts for seven days. Unit artifacts include JUnit setup/call/teardown
  totals, raw coverage and the collection report; logs show the 100 slowest
  phases. A hard timeout may prevent reports from being written and fails
  the aggregate. Uploads are required. Rerunning failed jobs replaces only
  their own artifacts; successful siblings from the same immutable source
  in the same workflow run remain usable. Reports must match the aggregate's
  source SHA and timing-baseline hash.

  The initial baseline is the successful #1031 report (36,191 collected
  outcomes, 2,481 modules, about 14,271 worker-seconds). API tests account for
  about 71% of duration, so subsystem-only shards would be imbalanced. The
  expected 20-30 minute unit lane is an estimate, not a demonstrated speedup;
  compare same-source CI runs, including setup, collection, aggregate latency
  and runner-minutes. Refresh measured costs with
  `python scripts/tests/ci_weights.py <all-four-unit.xml-paths> --source <run-url>`
  from the repository root; it writes the committed timing baseline. A future
  refresh must cover the complete unit collection, not one shard's report.
  The suite runs in parallel by default (`-n auto --dist loadscope` is baked
  into `addopts`). `loadscope` keeps each module's tests on one worker because
  a few `tests/api` modules use module/class-scoped fixtures that do not
  survive being split across workers. To debug a single test serially,
  override with `-n0`.

- The live-Postgres suites run in their own CI lane. `tests/claim`,
  `tests/scheduler`, `tests/storage`, `tests/coordinator` and `tests/vector`
  contain tests that need a real database and skip without one, so the
  narrowed sweep above does not exercise them. The `postgres` job in
  `.github/workflows/ci.yml` does, against a `pgvector/pgvector:pg16` service
  (CI pulls it through `mirror.gcr.io`, Google's Docker Hub mirror, because
  Docker Hub rate-limits unauthenticated pulls),
  running each suite as its own pytest process (a hang kills only its own
  process, so one suite cannot erase the others' results) with `-m postgres`,
  so unmarked unit items are not executed again. Gated files that
  live with their subsystem instead (`LANE_FILES` in `tests/pg_gate.py`:
  today one under `tests/bus`, one under `tests/worker` and one under
  `tests/session`, plus one under `tests/events`) each get their own
  step too, so a file that vanishes fails its own process; a static test fails
  any gated file that is in neither `LANE_DIRS` nor `LANE_FILES`. The one gate is
  `PRIMER_TEST_POSTGRES_URL` (`postgresql://user:pw@host:port/db`, optional
  `?schema=name`); the former `PRIMER_TEST_PG_DSN` and `PRIMER_PG_TEST_DSN` are
  deprecated aliases that warn. The URL must name its port; the gate refuses a
  port-less one, and a static test fails any test file that defaults a
  Postgres port, because 5432 on a dev host is often a developer's own
  database that the gated fixtures would drop tables in. Test code reads the
  gate in exactly one place,
  `tests/pg_gate.py`, and a static test fails if any other test file reads a
  gate name, or a constant aliasing one, from `os.environ`. A new gated test
  takes its marker and skip from that module (`postgres_marks`,
  `needs_postgres`, `require_postgres_url`). The gate is not the e2e server's
  Postgres capability: `tests/testconfig.yaml` expands `${VAR}` from the
  environment itself, and its example uses a different variable,
  `PRIMER_TEST_E2E_POSTGRES_DSN`. The gated fixtures are destructive (they DROP
  tables and DELETE leases, and some statements are unqualified, so a `?schema=`
  does not redirect them), so the gate refuses to open on the database
  `primer_e2e`, whatever the schema; it belongs to a live e2e server.

  The lane sets `PRIMER_REQUIRE_POSTGRES_TESTS=1`, the anti-silent-skip guard
  (`tests/conftest.py`). In that mode a Postgres-gated test that skips fails
  the run, a module under a lane directory that is skipped at collection fails
  it, the run refuses to start without the URL, and a suite in which no gated
  test passed fails. Check the `postgres lane: N Postgres-gated test(s)
  passed` line in each suite's log, not just the job status. A per-test
  `--timeout` (thread method) and a job `timeout-minutes` bound a hang, such as
  a leaked LISTEN watcher at teardown, to minutes; the lane runs with `-v` so the
  last node id printed before a timeout dump names the test that hung.

  To run it locally, use a throwaway container on a private loopback port,
  never a shared or host Postgres:

  ```bash
  docker run --rm -d --name pg-test -e POSTGRES_USER=primer -e POSTGRES_PASSWORD=primer \
    -e POSTGRES_DB=primer_test -p 127.0.0.1:55512:5432 pgvector/pgvector:pg16
  PRIMER_TEST_POSTGRES_URL=postgresql://primer:primer@127.0.0.1:55512/primer_test \
  PRIMER_REQUIRE_POSTGRES_TESTS=1 uv run pytest tests/claim -o addopts= -n 0 -v \
    --timeout=120 --timeout-method=thread   # then tests/scheduler, storage, coordinator, vector
  ```

  Wait for a real query to succeed before running: the image's `pg_isready`
  answers during its init phase, before the final restart.

### Docs

- Update the relevant subsystem doc under `docs/dev/subsystems/` and any
  architecture doc whose contract shifted.
- Update the agent-facing wiki page when the agent-visible behaviour changes.
  The platform wiki lives in the `primerhq/primer-wiki` repository (a PR to that
  repo, named in the primer PR body; fetched locally into `docs/wiki/` by
  `scripts/fetch_wiki.sh`). A primer change that needs new wiki text opens the
  wiki PR from a branch with the SAME name as the primer branch: the primer
  PR's CI runs against that wiki branch (`scripts/fetch_wiki.sh` picks it up
  from `GITHUB_HEAD_REF` when no explicit `PRIMER_WIKI_REF` is set), and the
  merge order is the wiki PR first, then the primer PR right after (nothing
  on primer `main` runs CI in between). It is the source the boot-time
  build writes into the `system` collection behind the version stamp, together
  with the generated reference for every live tool. It is the single source:
  keep concepts, exact reference links and worked calls consistent with the
  actual catalogue. Every reference page must be linked from a guide or
  section; the check includes generated, curated, session and client tools.
  There is no legacy source override or parallel docs/how-to ingest.
- The operator-facing docs now live in a separate external repo (the
  `primerhq.github.io` Pages site); update them there when an operator-visible
  surface changes.
- Update the MCP tool description for any new operation.

## 3. PR conventions

- Use conventional commit messages (`feat:`, `fix:`, `refactor:`, `chore:`,
  `docs:`).
- Do not add a `Co-Authored-By` footer.
- Never force-push to `main`.
- Keep the narrowed sweep (section 2, Tests) green at every commit, not just at the
  tip.
- In the PR description, list which of the five tracks were addressed and explain
  any track marked "not applicable".
- Never use em dash characters anywhere in commits, code, or docs; the docs hygiene
  suite rejects them.

## 4. Common pitfalls

- Do not poke private attributes across module boundaries. Why: reaching into
  another module's internals couples you to its implementation and breaks on
  refactor. How: use the public lookups instead, for example the worker pool shim's
  `workspace_id_for` and `workspace.state_path`.
- Do not hardcode `.state/` paths. Why: operators can override the workspace state
  template, so a hardcoded path silently writes to the wrong place. How: read
  `workspace.state_path` so operator-overridden templates keep working.
- Do not invent new `ProblemDetails` shapes. Why: the UI and CLI depend on the one
  stable RFC 7807 envelope and a bespoke shape breaks their error handling. How:
  route exceptions through `to_problem_details` in
  `primer.observability.turn_log_writer` (re-exported via `primer.api.errors`).
- Do not use em dash characters. Why: the tests/docs hygiene suite rejects them and
  the build fails. How: use hyphens, semicolons, or sentence breaks instead.
- Do not stage spec or plan files. Why: `docs/superpowers/` is gitignored and those
  artifacts are not part of the tracked source. How: keep specs and plans out of
  `git add`; commit only the shipped code, tests, and dev/operator docs.
- Do not inline secrets in tests. Why: committed keys and tokens are a leak and the
  hygiene suite flags them. How: read API keys and bearer tokens from env vars and
  skip the test when the var is unset.
- Do not leave a `SqliteStorageProvider` open at the end of a test. Why: an unclosed
  aiosqlite connection is finished by the garbage collector inside whichever test
  runs next, where its worker thread dies with "Event loop is closed" and the
  warning lands on the wrong test; one still referenced at exit keeps pytest from
  exiting. How: build the provider in a fixture that yields and awaits `aclose()`,
  or push `provider.aclose` on the `async_closers` fixture from a helper. The
  autouse guard in `tests/conftest.py` fails the test that leaks and names the
  `initialize()` call.

## 5. Where to find things

- `tests/conftest.py` - the in-memory `_FakeStorageProvider` and `_InMemoryStorage`
  helpers (plus `fake_storage_provider` and `fake_llm` fixtures), and the
  collection hook that keeps a subdirectory conftest's fixtures visible whatever
  the order of the file arguments (a pytest 9.1.x bug dropped them for a file
  listed after a root-level module; `tests/tooling/test_collection_order.py` pins
  it).
- `tests/api/conftest.py` - the FastAPI test client fixture (`app`, `client`, and
  `raw_client`).
- `tests/session/test_dispatch_turn_log.py` - the capturing-writer test pattern for
  turn-log events.
- `tests/docs/test_docs_hygiene.py` - the doc-rot hygiene tests, including the em
  dash and secret checks.
- `scripts/docs_verifier.py` - the consolidation verifier.
- `scripts/audit_touch_targets.py` - the mobile touch-target audit.

### Optional real-model recovery evidence

The separately reviewed [isolated local VM lane](w4-local-vm.md) uses explicit
local authority and a pure owner-reservation preflight before any VM boot. It
requires genuine model-wide holds and never fabricates GitHub receipts.

Do not run the manual W4 F1 case as a local debugging shortcut. Its isolated
runner, protected model-owner reservation and exact reviewed main source must
be authorized first. The normal live workflow excludes real models; manually
dispatching it does not exercise F1. The separate manual-only `w4-f1.yml` fails
closed on missing prerequisites and uploads actual or partial evidence. See
[sessions](subsystems/sessions.md#optional-real-model-w4-recovery-evidence) for
its process/lease/raw-evidence boundaries. Safe focused wiring tests are
`uv run pytest tests/tooling/test_w4_f1_contracts.py tests/tooling/test_w4_f1_relay.py
-o addopts= -n0`; they use synthetic in-memory transports, never a live model.
