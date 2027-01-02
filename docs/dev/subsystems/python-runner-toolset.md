# Python-runner toolset

## 1. Purpose

Registers a python module as a toolset. Source lives in the toolset record;
tools are derived from it by AST; calls execute out of process.

## 2. Conceptual model

The source is untrusted by construction: every user can write a Python
toolset, and so can an agent through `create_python_toolset`. Everything here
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
  the code.
- **The host owns every security-relevant identifier.** The tool names a
  yield kind; the host builds the `event_key` from the real
  `ToolContext`.
- **Scoped tool names.** Tools park under `{toolset_id}__{tool_id}`
  because the resume registry is keyed process-wide and python tool names
  are the author's choice.
- **One shared resume hook, found by the scoped name.** No other tool parks
  under one, so nothing is registered: a server that has not built the
  toolset since it started still goes on with a tool that waited before.

## 4. Code layout

| File | Responsibility |
| --- | --- |
| `docstring.py` | Google docstring to the purpose/when/args anatomy `make_tool` enforces. Pure. |
| `schema.py` | Function signature to a self-contained JSON Schema. Pure, AST-based; a parameter default must be a literal (read with `ast.literal_eval`), anything else is a `SchemaError` naming the parameter. `X | None` maps to `{"type": [X, "null"]}` (a wider union to an `anyOf` with `{"type": "null"}`), never OpenAPI's `nullable`, which Draft 2020-12 ignores. |
| `registration.py` | Collects `@primer_tool` / `@resumes` and builds `Tool` descriptors. |
| `protocol.py` | The host side of the shim wire format. |
| `_shim.py` | What runs in the process: the runner of the code and `ctx`, shipped as a source string. |
| `runners.py` | `LocalHardenedRunner`, isolation detection. |
| `network.py` | The connections the code asks for: judged by the egress rule, opened by primer. |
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

### Where the code runs

Every call gets a fresh process next to the one that serves the call: the worker for a session, the API for a page. A
workspace plays no part in it, so a tool works the same from any workspace and from none. What the code needs from a
workspace it reaches through primer, with `ctx.files`.

`GET /v1/toolsets/{id}/runtime` reports the isolation level of the API's host. A worker on another host may have another.

### Who runs a tool, and who writes one

`PythonToolsetProvider.required_role` is `user`: whoever may use the toolset may run its tools. The person is the one
the agent, the page or the code acts for. They own the toolset, it is shared with them, or it or the one tool is public
(`toolset_use` in `primer/access/tools.py`). Approval policies apply as to any tool. What the code asks of primer is
judged by the same person's access (section "Calls to primer").

Every signed-in user writes a Python toolset and owns what they make, and everybody with full access changes it. Only on a
host that cannot confine the code (`confines_tools` in `runners.py`, see
[python-tool-isolation](../architecture/python-tool-isolation.md)) are these writes an admin's: there the code could go
around the access of the person it runs for. `_python_admin_reason` (`primer/toolset/toolset_checks.py`) says so on the
routes, the system tools and the `crud` tools alike.

`own_python_fields` in the same file sets what the server says of a source, whatever the client sent: `source_version`,
and `needs_confinement`, which is true when the one who last changed the source is not an admin. Saving the same source
again changes neither. Such code is refused at run time by a server that cannot confine it.

### The source has a size cap

`ast.parse` memory grows super-linearly in source size (a 4 MB source peaked
near 2 GB RSS), so the registrar caps source at
`MAX_PYTHON_TOOLSET_SOURCE_BYTES` (256 KiB of encoded bytes), enforced in
`_parse_and_collect` -- the one funnel every parse path goes through -- right
before `ast.parse` runs. Over the cap raises `SourceTooLargeError` (a kind of
`RegistrationError`): the save path answers 422
`invalid_python_toolset` naming the limit, and the dry-run `/validate` route
answers 413 `/errors/payload-too-large` with `limit_bytes`.

### The management tools carry the toolset router's rules

`create_python_toolset` and `update_python_toolset_source` (`primer/toolset/_python_tools.py`, on the `crud` toolset)
write the Toolset row directly, so they apply the same rules as `/v1/toolsets` themselves: who may write
(`toolset_admin_reason`) and the guards of the shared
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
host    -> {module, fn, phase: "call"|"resume", args, ctx, payload, meta, limits, env, filter, landlock, no_calls}
sandbox -> {tool, arguments}                               a call to primer, as often as the code makes one
host    -> {ok: true, text}                                what the tool behind it answered
         | {ok: false, error: {type, message}}             raised in the code as PrimerError
sandbox -> {connect: [host, port], timeout}                a connection, as often as the code opens one
host    -> []                                              with the open socket, which an empty line confirms
         | [errno, reason] or [reason]                     raised in the code as OSError
sandbox -> {ok: true, value}                               the end, and the only line without a newline
         | {ok: true, yield: {kind, params, meta}}
         | {ok: false, error: {type, message, traceback}}
```

Stdin is one end of a socket pair, because a descriptor cannot go through a pipe. primer keeps its own copy of a
connection until the process confirms that it has it: macOS loses one that is closed earlier.

The shim keeps private copies of stdin and stdout and gives the code an empty input and stderr in their place, so a
`print` cannot get between a call and its answer. Calls go one after the other, also from threads.

Output that is not exactly one response object at the end is an error, never a value: a runner that died half way must
not be able to look like a tool that succeeded. One line may hold `STDOUT_CAP_BYTES` (16 MiB). A longer answer of a tool
reaches the code as the error `too-large`.

`env` holds the toolset's environment values. The process starts without them and sets them once its limits are in
force, so that a name such as `PATH` cannot steer how it is confined.

A value may name a secret as `${secret:NAME}`. `PythonConfig.secrets_read_at_use` keeps such a reference as it is when
the toolset is saved and when its provider is built, and `PythonToolsetProvider` reads the secret at each call, as the
person the tool runs for. Without access to it the tool does not run, and the error names the secret. In a page that
person is the viewer, and their consent for the tool, or for an agent or a graph that uses it, covers the secrets its
toolset names.

`no_calls` is a sentence. When it is set, every call raises `PrimerError` of type `not-available` with that sentence and
primer is not asked. It is set for a call without a context: nobody can be named for an agent that was started over MCP,
and a wait that an older release stored does not say.

### Calls to primer

`call_primer` in `door.py` sends each call through `system__call_tool` with the context of the Python tool's own call, so
access, roles, approvals and the events are decided where they are for an agent. The person is the one the tool runs for.
The agent's list of tools does not limit the code.

The context carries `can_wait=False`. `call_tool` then refuses a tool that is listed as one that waits (`cannot-wait`)
and a call that needs an approval (`approval-required`), before anything runs.

The code may do what that person may, whoever wrote it: a tool that an admin runs can change the server's settings. Only
`system__call_tool` itself is out of reach, because the code names the tool behind it. A tool that a page called stays
held to what a page may do (`primer/artifacts/never.py`), because the person of the call carries the page's id.

An agent the code runs follows that agent's own rules. When it has to wait for a person, its run ends: what it waited for
is cleared as a cancel would do, and the code gets `needs-a-person` with the question.

At most `MAX_NESTED` calls from code stand inside each other (`too-deep`), because each holds a process.

The time limit of a tool counts its own work, and opening a connection is part of it. `off_the_clock` stops the clock
while primer answers a call.

A Stop ends the process and the inner call together. A write that is not interruptible gets a few seconds to end first
(`through_a_cancel` in `primer/agent/stoppable_call.py`). After each call `call_primer` looks at the Stop itself, because
a tool can swallow the cancel.

Every inner call writes the event `tool.called` with `via`, the name of the Python tool.

A call from a page has no session. The person is then the viewer, and `ctx.files` raises `no-workspace`. An agent that
the page starts with `system__invoke_agent`, itself or in the code of a tool, has no session either.
`ToolExecutionManager.context_for` gives its calls the viewer and `can_wait=False`, so its Python tools use primer and a
tool that waits is refused. An agent started through `/v1/page/runs` has a session. The MCP endpoint offers no Python
tools.

### Yielding and resume

The tool names a *kind*; the host builds the `event_key` from the real
`ToolContext`. A function that could supply its own key could name
`ask_user:{another_session}:{their_tcid}` and resume a park it does not own.

Tools park under a **scoped** name, `{toolset_id}__{tool_id}`, so two toolsets
that both define `ask` do not collide.

One module-level `python_tool_resume` serves every python tool. Nothing is
registered: `get_resume_hook` answers it for any scoped name that has no hook of
its own.

Resume hooks receive a `ResumeContext` (see
`primer/worker/yield_resume_registry.py`) carrying the tool name, call id,
session and an async `resolve_provider`. That is how the shared hook finds
which toolset's source to run.

The park keeps the person and the ids of the first call (`resume_metadata["initiated_by"]` and `["ctx"]`). Before the
second function runs, `PythonToolsetProvider` asks again whether that person may use the tool, with the role they hold
then. It calls primer as the first function does, but it cannot wait again, and it cannot run a graph, which needs the
services of a live turn.

The second function is the author's code and takes as long as it takes. The shared hook runs it under the Stop of the
turn around it. That of a stored wait has no turn: it runs in the background of the server that fired the wait
([sessions](sessions.md), section 12). A job marks its call as started before it, so a lost worker does not run it twice.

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
with an example, because these names stand in no Python documentation. `PythonSandboxNote.tsx` says whether the server
confines the code, from `confines_code` of the runtime route.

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

- **Code never gets more than the person it runs for.** Each call to primer and
  each secret is allowed or refused by the access of that person, never by the
  access of the author.
- **Code reaches no address that primer's own tools may not.** Where the host
  confines the code, primer opens every connection, by the same rule.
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
between the process and primer, `test_door.py` what is allowed, and
`test_network.py` the connections.

## 11. Historical decisions

- **Code runs next to primer, not in the workspace of its caller.** Why: a page
  has no workspace, and a tool has to work the same wherever it is called.
- **Code runs in a process of its own, not inside the worker.** Why: Python
  cannot confine code in its own process, where every object of primer is in
  reach. The operating system can confine a process.
- **Code asks primer over its own stdin and stdout, not over the network.**
  Why: an address with a token in the hands of a tool's code could be used from
  anywhere and after the call.
- **Code has no way to wait.** Why: its process is held open while primer
  answers, and a question to a person has no end anybody can name.

### Watch parks

A python tool's `watch_files(paths)` parks on `watch:{session}[:{graph node}]:{tool_call}` (the node only inside a graph, as for `ask_user` and
timers). `to_yielded` writes `paths`, `batch_window_ms` (default 250, 0 to 5000) and `workspace_id` at the TOP of `resume_metadata`, where the
`WatcherManager` and the write wake read them, after the built-in tool's checks: no absolute path, no `..` segment, 1 to 200 paths, and a
workspace (all `YieldKindError`, answered to the tool as an error result). The original `params` stay beside them.
