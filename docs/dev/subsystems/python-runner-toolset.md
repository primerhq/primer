# Python-runner toolset

## 1. Purpose

Registers a python module as a toolset. Source lives in the toolset record;
tools are derived from it by AST; calls execute out of process.

## 2. Conceptual model

The source is untrusted by construction: agents can reach
`create_python_toolset`, so an agent can author a tool. Everything here
follows from that. The host reads the module structurally and never
imports it; the sandbox runs it in a fresh process whose syscalls, resources and (under Landlock, see `docs/dev/architecture/python-tool-isolation.md`) files are bounded to its scratch dir; and
the two sides talk over one JSON round trip whose shape the host
validates.

Registration and execution are therefore completely separate concerns. A
module that raises at import time still registers cleanly, because
registration never ran it.

## 3. Architecture patterns implemented

- **Structural inspection over evaluation.** Annotations are mapped over
  the AST rather than evaluated, so building a tool descriptor cannot run
  operator code.
- **The host owns every security-relevant identifier.** The tool names a
  yield kind; the host builds the `event_key` from the real
  `ToolContext`.
- **Scoped tool names.** Tools park under `{toolset_id}__{tool_id}`
  because the resume registry is keyed process-wide and python tool names
  are operator-chosen.
- **One shared resume hook, not a closure per tool.**
  `register_resume_hook` is idempotent on the (name, hook) pair, so a
  module-level function lets a provider rebuild re-register harmlessly.

## 4. Code layout

| File | Responsibility |
| --- | --- |
| `docstring.py` | Google docstring to the purpose/when/args anatomy `make_tool` enforces. Pure. |
| `schema.py` | Function signature to a self-contained JSON Schema. Pure, AST-based; a parameter default must be a literal (read with `ast.literal_eval`), anything else is a `SchemaError` naming the parameter. `X | None` maps to `{"type": [X, "null"]}` (a wider union to an `anyOf` with `{"type": "null"}`), never OpenAPI's `nullable`, which Draft 2020-12 ignores. |
| `registration.py` | Collects `@primer_tool` / `@resumes` and builds `Tool` descriptors. |
| `protocol.py` | The host side of the shim wire format. |
| `_shim.py` | The in-sandbox runner and `ctx`, shipped as a source string. |
| `runners.py` | `LocalHardenedRunner`, `SandboxRunner`, isolation detection. |
| `yielding.py` | Yield request to `Yielded`, with host-built event keys. |
| `provider.py` | `PythonToolsetProvider` plus the shared resume hook. |
| `door.py` | The calls the code makes to primer: what is refused, and the one way in, `system__call_tool`. |

## 5. Data model

The durable state is the toolset record: its source, its
`source_version`, and the `Tool` descriptors derived from them. Nothing
the sandbox produces is persisted except through the normal tool-result
path. `RegisteredTool.lineno` is carried alongside each descriptor so the
console outline can jump to a function.

## 6. Lifecycle

### Registration never executes the module

The source is untrusted: agents can reach `create_python_toolset`, so an agent
can author a tool. The host therefore inspects it structurally and never
imports it. Annotations are mapped over the AST rather than evaluated, for the
same reason. A module that raises at import time still registers cleanly, and
there is a test asserting that.

### Runner selection (per call)

The runner is chosen PER CALL, keyed on the calling workspace, because the
provider is built process-wide per toolset row with no workspace context.
`PythonToolsetProvider` takes an optional `sandbox_runner_for` resolver
(wired by the app lifespan through `_build_default_toolset_factory`'s
`workspace_registry`): a call whose `ToolContext.workspace_id` resolves to
a workspace with a live sandbox (container/k8s backends) runs in that
sandbox via `SandboxRunner` (isolation `container`); every other call
runs on the hardened local runner. A workspace that HAS a sandbox never
falls back to the local one: if its sandbox cannot be resolved the call
fails with a clear error, because running the tool on the host instead of
its container would be a downgrade of the isolation the deployment
configured.

The resolved runner is cached per workspace on the provider; a
`sandbox.gone` handle (the runtime client's self-eviction) is re-resolved
on the next call, and a resolution that raised is not cached. The cache is
a small LRU (`_SANDBOX_RUNNER_CACHE_MAX`, default 64): at the bound the
least-recently-used entry is dropped, and a GONE (dead) runner is closed
as it goes - a re-resolution that replaces a GONE entry closes the
replaced handle at the swap, and the new entry takes the MRU spot - while
a live one is only dropped - a closed runtime client
cannot reconnect, and the backend still owns a live workspace - so a
long-lived process does not keep one dead handle per distinct workspace
id. The toolset
env (secrets unwrapped) reaches the sandbox runner the same way it reaches
the local one.

A resume rides the runner the call parked on: `to_yielded` stamps
`workspace_id` into every python-tool park's metadata, and
`resume_tool` resolves the runner from it (a park from before the stamp,
or one with no workspace, resolves to the local runner, as before).

`PythonConfig.image` is the runner image the toolset REQUESTS. A call from
a container workspace runs inside that workspace's own runtime container,
whose image comes from the workspace template, so the field is
informational: `GET /v1/toolsets/{id}/runtime` reports it beside
`container_isolation` (whether the per-call sandbox resolver is wired in
this deployment) and the local `isolation_level`. To pick the runner image
for real, set it on the workspace template.

### The source has a size cap

`ast.parse` memory grows super-linearly in source size (a 4 MB source peaked
near 2 GB RSS), so the registrar caps source at
`MAX_PYTHON_TOOLSET_SOURCE_BYTES` (256 KiB of encoded bytes), enforced in
`_parse_and_collect` -- the one funnel every parse path goes through -- right
before `ast.parse` runs. Over the cap raises `SourceTooLargeError` (a kind of
`RegistrationError`): the admin save path answers 422
`invalid_python_toolset` naming the limit, and the dry-run `/validate` route
answers 413 `/errors/payload-too-large` with `limit_bytes`.

### The management tools carry the toolset router's rules

`create_python_toolset` and `update_python_toolset_source` (`primer/toolset/_python_tools.py`, on the `crud` toolset, admin-gated)
write the Toolset row directly, so they apply the same guards as `/v1/toolsets` themselves, through the shared
`toolset_guards()` declaration the system toolset's table also uses: a reserved id (a built-in toolset such as `system` or
`web`, or a scope id such as `external`, `workspace`, `workspace_ext`, `client`) cannot be created, answered as a typed
`conflict` error before any source is parsed. An update also evicts the registry's cached adapter
(`ProviderRegistry.invalidate_toolset`, which publishes on the invalidation bus when one is bound), exactly as the router does:
the registry caches the adapter by id and the python adapter registers its tools from `config.source` when it is built, so without
the eviction the old source would keep serving until a restart. The tool is therefore a row write then a cache eviction and is
declared `interruptible=False`. Registration failures and an unknown id keep the untyped `{"ok": false, "error": ...}` answer.
`build_crud_toolset(provider_registry=...)` carries the registry in (the app wiring passes it; standalone builds skip the eviction).

### Wire protocol

The process and primer talk over the process's stdin and stdout, one line of JSON at a time:

```
host    -> {module, fn, phase: "call"|"resume", args, ctx, payload, meta, limits, allow_network, no_calls}
sandbox -> {tool, arguments}                               a call to primer, as often as the code makes one
host    -> {ok: true, text}                                what the tool behind it answered
         | {ok: false, error: {type, message}}             raised in the code as PrimerError
sandbox -> {ok: true, value}                               the end, and the only line without a newline
         | {ok: true, yield: {kind, params, meta}}
         | {ok: false, error: {type, message, traceback}}
```

The shim keeps private copies of stdin and stdout and gives the code an empty input and stderr in their place, so a
`print` or a started program cannot get between a call and its answer. Calls go one after the other, also from threads.

Output that is not exactly one response object at the end is an error, never a value: a runner that died half way must
not be able to look like a tool that succeeded. One line may hold `STDOUT_CAP_BYTES` (16 MiB). A longer answer of a tool
reaches the code as the error `too-large`.

`no_calls` is a sentence. When it is set, every call raises `PrimerError` of type `not-available` with that sentence and
primer is not asked. It is set for the second function of a tool that waits, and in a workspace whose runtime is older
than protocol 1.10.

In the sandbox of a workspace the lines travel through `Sandbox.converse`: the runtime keeps the input of the command
open (`stdin_open`), and primer sends each answer with `exec_stdin`. `python3` is looked up on the sandbox's own `PATH`.

### Calls to primer

`call_primer` in `door.py` sends each call through `system__call_tool` with the context of the Python tool's own call, so
access, roles, approvals, secrets and the events are decided where they are for an agent. The person is the one the tool
runs for. The agent's list of tools does not limit the code.

The context carries `can_wait=False`. `call_tool` then refuses a tool that is listed as one that waits (`cannot-wait`)
and a call that needs an approval (`approval-required`), before anything runs.

Out of reach for everybody is what a page may never do (`primer/artifacts/never.py`), and `system__call_tool` itself. A
tool made from a route is judged by its route, so a new route is refused until it stands in one of the lists there. The
error type is `forbidden`.

An agent the code runs follows that agent's own rules. When it has to wait for a person, its run ends: what it waited for
is cleared as a cancel would do, and the code gets `needs-a-person` with the question.

At most `MAX_NESTED` calls from code stand inside each other (`too-deep`), because each holds a process.

The time limit of a tool counts its own work. `off_the_clock` stops the clock while primer answers.

A Stop ends the process and the inner call together. A write that is not interruptible gets a few seconds to end first
(`through_a_cancel` in `primer/agent/stoppable_call.py`). After each call `call_primer` looks at the Stop itself, because
a tool can swallow the cancel.

Every inner call writes the event `tool.called` with `via`, the name of the Python tool.

A call over MCP has no session. The person is then the one who asked, and `ctx.files` raises `no-workspace`.

### Yielding and resume

The tool names a *kind*; the host builds the `event_key` from the real
`ToolContext`. A function that could supply its own key could name
`ask_user:{another_session}:{their_tcid}` and resume a park it does not own.

Tools park under a **scoped** name, `{toolset_id}__{tool_id}`. The resume
registry is keyed by tool name process-wide and python tool names are
operator-chosen, so two toolsets both defining `ask` would otherwise collide.

One module-level `python_tool_resume` serves every python tool rather than a
closure per tool: `register_resume_hook` is idempotent on the (name, hook)
pair, so a shared function lets a provider rebuild re-register harmlessly
where a closure would trip the overwrite guard every time.

Resume hooks receive a `ResumeContext` (see
`primer/worker/yield_resume_registry.py`) carrying the tool name, call id,
session and an async `resolve_provider`. That is how the shared hook finds
which toolset's source to run.

## 7. Persistence

### source_version

Stamped into `resume_metadata` at park time and checked on resume. If the
source moved, the resume refuses: running current code against an answer to
the old question is worse than refusing, because the operator answered a
prompt the new code may no longer ask. The server owns the bump, so two
concurrent editors cannot land on the same number.

## 8. Public surfaces

### The console

`PythonSourceEditor.tsx` in `web/src/features/platform/capabilities/` is the editor of the Source field, a small
CodeMirror that loads only when a Python toolset is open. `PythonToolHelp.tsx` below it lists what the code can call,
with an example, because these names stand in no Python documentation.

### Validation

`POST /v1/toolsets/{id}/validate` runs `register_module` against candidate
source and returns the tools it would produce, or the error with its field
and line. It never persists.

It always answers 200. Source that does not register is the normal state of a
half-written function, so treating it as an HTTP error would make the
editor's happy path an error path. The PUT route still 422s, because there an
invalid source is a rejected write.

Each tool in the answer carries the line it starts on (`RegisteredTool.lineno`).

## 9. Internal contracts

- **Code never gets more than the person it runs for.** Each call to primer is
  allowed or refused by the access of that person, never by the access of the
  author.
- **Output that is not exactly one response object is an error, never a
  value.** A runner that died half way must not be able to look like a
  tool that succeeded.
- **A tool may name a yield KIND, never an event key.** A function that
  could supply its own key could name `ask_user:{another_session}:{their_tcid}`
  and resume a park it does not own.
- **A moved `source_version` refuses the resume.** Running current code
  against an answer to the old question is worse than refusing, because
  the operator answered a prompt the new code may no longer ask.
- **Validation always answers 200; the PUT still 422s.** Source that does
  not register is the normal state of a half-written function, so treating
  it as an HTTP error would make the editor's happy path an error path. A
  save is a different question, and an invalid source is a rejected write.

## 10. Testing patterns

The pure halves (`docstring.py`, `schema.py`) are unit-tested directly.
Registration is tested against modules that would fail if they were ever
imported, which is what pins the never-execute contract. The runner is
exercised end to end through `tests/toolset/`. `test_calls.py` holds the line
between the process and primer, `test_door.py` what is allowed.

## 11. Historical decisions

- **Code asks primer over its own stdin and stdout, not over the network.**
  Why: the runner may deny the network, and an address with a token in the
  hands of a tool's code could be used from anywhere and after the call.
- **Code has no way to wait.** Why: its process is held open while primer
  answers, and a question to a person has no end anybody can name.

### Watch parks

A python tool's `watch_files(paths)` parks on `watch:{session}[:{graph node}]:{tool_call}` (the node only inside a graph, as for `ask_user` and
timers). `to_yielded` writes `paths`, `batch_window_ms` (default 250, 0 to 5000) and `workspace_id` at the TOP of `resume_metadata`, where the
`WatcherManager` and the write wake read them, after the built-in tool's checks: no absolute path, no `..` segment, 1 to 200 paths, and a
workspace (all `YieldKindError`, answered to the tool as an error result). The original `params` stay beside them.
