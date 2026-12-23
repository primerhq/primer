# Tool descriptions

## 1. Purpose

Every agent-facing tool carries one description that the model reads to decide
what the tool does, when to call it, and how to interpret the answer. This doc
is the style guide for the registry that owns those descriptions
(`primer/toolset/tool_docs/`), the layout every rendered description follows,
the error-type vocabulary a doc may use, and the guard that keeps the registry
and the live tool catalogue in lockstep (`tests/toolset/test_tool_docs.py`).

The catalogue covers the curated toolsets (`system`, `misc`, `workspaces`,
`web`, and the rest), the generated REST-backed toolsets (`agents`, `admin`,
and so on), the `workspace` session file tools, the `client` console tool, and
the three MCP endpoint meta tools (`mcp_endpoint__list_tools`,
`mcp_endpoint__find_tools`, `mcp_endpoint__call_tool`). Operator-added toolsets
(MCP, Python) and caller-attached external tools are out of scope: their
definitions arrive at runtime from outside this repo.

## 2. Visual overview

```mermaid
flowchart LR
    subgraph sources["one doc per tool"]
        M1["tool_docs/misc.py"]
        M2["tool_docs/system/<area>.py"]
        M3["tool_docs/agents_api.py"]
        M4["tool_docs/mcp_endpoint.py"]
    end
    M1 & M2 & M3 & M4 --> R["tool_docs registry: doc_for, render_doc"]
    R --> B1["make_tool (curated toolsets)"]
    R --> B2["generated route build (REST-backed)"]
    R --> B3["_workspace_tool_descriptor (session tools)"]
    R --> B4["META_TOOL_DESCRIPTIONS (MCP meta tools)"]
    B1 & B2 & B3 & B4 --> T["Tool.description + Tool.examples"]
    T --> LLM["the model's tool list"]
    T --> WIKI["generated wiki reference pages"]
    G["guard: tests/toolset/test_tool_docs.py"] -.-> R
    G -.-> LIVE["live catalogue (reserved_tools)"]
```

A tool with a doc gets the rendered doc; a tool without one keeps its inline
text until its batch lands the doc. The guard runs over the live catalogue and
the registry and fails the build when they drift.

## 3. Public surface

- `primer/toolset/tool_docs/__init__.py` - `ToolDoc`, `ToolErrorDoc`,
  `doc_for`, `render_doc`, `validated_examples`, `resolve_description`,
  `all_docs`.
- `primer/toolset/tool_docs/<toolset_id>.py` - one module per toolset, each
  exporting `DOCS: dict[str, ToolDoc]` keyed by the bare tool id. The module
  name is the canonical toolset id (`primer/common/toolset_ids.py`), so the
  retired spellings (`_misc`, `_system`, ...) resolve to the same module.
  The `system` toolset is the exception to one module per toolset: it spans
  every content batch, so its docs live in `tool_docs/system/<area>.py`
  (area names: `access`, `web`, `models`, `agents`, `knowledge`, `toolsets`,
  `automation`, `sessions`, `secrets`), one per batch area; the package's `__init__`
  merges the area modules into its `DOCS` and fails the build when a bare
  tool id appears in two of them.
- `tests/toolset/test_tool_docs.py` - the guard: layout, builders, and the
  catalogue lockstep check.
- `tests/toolset/_tool_docs_pending.py` - `PENDING`, the frozenset of live
  scoped ids without a doc yet, plus the three meta tools.
- The builders: `make_tool` in `primer/toolset/_describe.py` (curated
  toolsets, including `client`); the generated build in
  `primer/api/route_tools.py`; `_workspace_tool_descriptor` in
  `primer/agent/tool_manager.py` and `session_tool_descriptors` in
  `primer/toolset/tool_catalog.py` (the `workspace` session tools, both
  through the shared `resolve_description`); `META_TOOL_DESCRIPTIONS` in
  `primer/mcp/meta_tools.py`.

## 4. The layout

`render_doc` emits the fields in this fixed order:

    <purpose>

    Use when <when to use it; name the near miss and the tool to use instead when one exists>
    Returns: <what a successful call carries>
    Errors: <type> means <what it means to the agent>; <type> means <...>
    Example: <compact json args> -> <illustrative result>
    Example: <compact json args> -> error <type>: <what the error says>

The rules, in force for every doc:

- **Plain words.** No REST paths, no internal ticket or audit ids, no "the
  matching ... operation" (the phrase the generated fallback used to emit; the
  guard rejects it in a rendered doc).
- **purpose**: one imperative sentence. Non-empty.
- **when**: starts with `Use when`. Carries the near miss: when a sibling tool
  looks like the right answer, say which one to use instead.
- **Returns:** what a success carries, naming the keys the handler really
  emits. Non-empty.
- **Errors:** the types the handler really answers (read the handler; the
  glossary in section 6), each with what it means to the agent. At least one.
- **Examples:** at least two `Example:` lines, at least one showing an error
  result (its `returns` starts with `error <type>:`). Every example's args
  validate against the tool's `args_schema` at catalogue build, so a schema
  change that breaks an example fails the build instead of the agent's turn,
  in one reversed direction: an example whose `returns` starts with
  `error validation-error:` must carry args that FAIL the schema (the builder
  refuses it when they pass), because the invalidity is the error it
  demonstrates and schema-valid args could not trigger a validation error.
  Example values are plausible (real-looking ids, names, numbers); never
  `foo`, `x` or `123`.
- **One source per tool.** A tool with a registry doc passes no inline
  `purpose`/`when`/`examples` (curated), no `purpose`/`use_when` route
  metadata (routes), and no class `description`/`examples` (workspace tools,
  until their batch removes them). Passing both is a `ValueError` at build.
- **Length.** A rendered description is at most 2000 characters, asserted per
  tool by the guard. Long tools crowd a bound agent's context; cut the
  examples first, then the errors, never the purpose. Three tools are the
  exception, at 3000: the workspace-creation tools
  (`workspaces__create_workspace`, `workspaces__create_workspace_template`,
  `workspaces__update_workspace_template`), whose pinned provider notes
  (admin-only fields, placement, caps, env-name rule, docker 503 rule) push
  them over 2000: the pinned facts are what an agent needs to call them
  correctly, so the cap bends rather than the facts.

## 5. The error types

The `type` a doc may name under `Errors:` and in an error example, one line
per type on what it means to the agent:

- `not-found`: the named entity does not exist or is not visible to the caller.
- `bad-request`: the request is well-formed enough to reach the handler but semantically wrong (an unparseable expression, an unknown value the schema admits).
- `conflict`: the request is valid but contradicts the current state (a duplicate, a stale version).
- `forbidden`: the caller is authenticated but not allowed to do this to this entity.
- `validation-error`: the arguments do not match the tool's schema (a missing required field, an out-of-range value).
- `storage-error`: a backend storage failure while reading or writing the row.
- `provider-error`: an external provider (a model backend, a toolset's remote backend) rejected the call.
- `unavailable`: the tool or its backend cannot serve the call right now.
- `backend-error`: an internal failure with no more specific type.
- `internal`: the route hit an internal failure it could not classify; the message names what failed, and nothing about the arguments is wrong.
- `workspace-unreachable`: the run's workspace runtime did not answer a read of its files (a workspace-backed run); the data is presumably intact, so retry once the workspace is reachable.
- `machine-offline`: the workspace is on a remote machine that is not connected; nothing changed, so retry once the machine is back.
- `tool-error`: the handler's catch-all: a failure the handler could not
  classify more precisely (a backend or external system failure while the
  tool did its work); the message is what the handler saw.
- `unsupported-surface`: the call is not supported on the surface it was made from.
- `sign-in-required`: the tool needs an OAuth sign-in that has not been completed; the answer carries the consent path.
- `search-error`: the search backend failed while answering the query.
- `not-implemented`: the operation exists in the vocabulary but is not implemented in this build.
- `approval-required`: the call is approval-gated and parked for a decision, not failed.
- `hop-limit`: the peer-message chain reached the hop bound (8 by default, the env-tuned `PRIMER_MAX_INVOCATION_DEPTH`); the answer says to reply without messaging another session.
- `rate-limited`: the session already sent 20 messages in the last 10 minutes; the answer carries the retry time.
- `tool-call-error`: the inner dispatch raised: the toolset's own handler failed while `call_tool` ran the named tool.
- `route-tool-timeout`: the generated REST dispatch timed out.
- `route-tool-app-unavailable`: the dispatch reached no application to run against.
- `route-tool-recursion`: a generated route tool tried to dispatch itself.
- `route-tool-invalid-path-argument`: a path argument that would have routed to a different operation.
- `route-tool-response-encoding-rejected`: the response body could not be encoded for the answer.
- `route-tool-response-too-large`: the response body exceeded the size bound.
- `route-tool-stream-failed`: a streamed response failed mid-stream.

The MCP meta tools answer with fixed in-band codes instead of the table above:
`tool_unavailable`, `access_denied`, `invalid_arguments`, `tool_failed`,
`invalid_cursor`. Those five join the known list for the `mcp_endpoint`
module only; the guard's meta tool check enforces that.

## 6. How to add a new implementation

To document a tool (the batch workflow):

1. Read the handler. Note what a success returns (the exact keys) and every
   error it can answer, with the `error_type` it actually stamps.
2. Add the `ToolDoc` to `primer/toolset/tool_docs/<toolset_id>.py` (create the
   module if your batch is the first for that toolset), keyed by the bare tool
   id.
3. Remove the inline text at the construction site: `purpose`/`when`/
   `examples` from the `make_tool` call, `purpose`/`use_when` from the route
   metadata, or the class `description`/`examples` for a workspace tool. The
   builder refuses a tool that carries both. A factory that builds many
   tools from one inline template (`_crud_tools_for`, `_fetch_models_tool`,
   `access_tools`, `web_active_config_tools`) passes the template through
   `inline_unless_documented` (`primer.toolset.tool_docs`), which yields `{}`
   once a registry doc owns the tool.
4. Rerun the pending generator so the id leaves `PENDING`:
   `uv run python scripts/gen_tool_docs_pending.py`.
5. Run `uv run pytest tests/toolset/test_tool_docs.py -q -n0`.

The worked example is the pilot: `misc__get_datetime`, in
`primer/toolset/tool_docs/misc.py`:

    "get_datetime": ToolDoc(
        purpose=(
            "Return the current date and time as ISO 8601 with the Unix "
            "epoch, in the requested timezone."
        ),
        when=(
            "Use when you need the real current time; do not estimate it or "
            "reuse a time from earlier in the conversation."
        ),
        returns=(
            "`{datetime, timezone, unix}`: the ISO 8601 string, the IANA "
            "name in effect (UTC when none is given), and the Unix epoch "
            "seconds."
        ),
        errors=(
            ToolErrorDoc(type="validation-error",
                         meaning="the timezone argument is not a string"),
            ToolErrorDoc(type="bad-request",
                         meaning="the timezone name is not a known IANA zone"),
        ),
        examples=(
            ToolExample(
                args={"timezone": "America/New_York"},
                returns='{"datetime":"2026-12-03T09:00:00-05:00","timezone":"America/New_York","unix":1796306400.0}',
            ),
            ToolExample(
                args={"timezone": "Mars/Olympus_Mons"},
                returns="error bad-request: unknown timezone",
            ),
        ),
    )

Rendered, the model sees the purpose, the `Use when` line, `Returns:`,
`Errors:`, and the two `Example:` lines in that order; the generated wiki
reference page for the tool shows the same text (it renders `Tool.description`
and `Tool.examples` and needed no change).

## 7. Existing implementations

- `primer/toolset/tool_docs/misc.py` - the pilot: the `misc` toolset's five
  tools, `calculate`, `get_datetime`, `hash`, `inform_user` and `uuid_v4`.
- `primer/toolset/tool_docs/system/secrets.py` - the `system` toolset's
  `secret` area: `list_secrets`, `create_secret`, `update_secret` and
  `delete_secret`.
- `primer/toolset/tool_docs/secrets.py` - the generated `secrets` route
  toolset's four operations: `find`, `get`, `get_access` and `put_access`.

The remaining toolsets and the generated, `workspace` and `client` scopes
have no docs yet: their tools sit in `PENDING`, and later batches land the
rest of the catalogue.

## 8. Wiring

- `doc_for(toolset_id, tool_id)` imports `primer/toolset/tool_docs/<id>`
  lazily and memoises the result (a missing module is probed once and cached
  as absent), so the 500+ `make_tool` calls at catalogue build each pay at
  most one import, and a toolset with no docs yet answers `None` cleanly.
- `make_tool` looks the doc up by the toolset id and bare id it was given; the
  generated route build looks it up by the scoped id it derived from the route,
  and raises when a documented route also declares `purpose`/`use_when`
  metadata.
- The generated build's blueprint round-trip re-derives a documented tool's
  examples from the registry (`_registry_examples` in
  `primer/api/route_tools.py`), because the blueprint stores the rendered
  description and the doc is the one source of its examples.
- `resolve_description` is the one resolver for a tool built from class or
  inline text: the tool-manager descriptor (`_workspace_tool_descriptor`)
  and the session catalogue (`session_tool_descriptors` in
  `primer/toolset/tool_catalog.py`) both call it, so the seven `workspace`
  tools never read two descriptions (one for the model, another for the
  catalogue) once a `workspace` doc lands.
- `META_TOOL_DESCRIPTIONS` builds each meta tool's description from
  `doc_for("mcp_endpoint", name)` and falls back to the fixed text until a
  batch lands the `mcp_endpoint` module.
- The generated wiki reference pages render `Tool.description` and
  `Tool.examples` as-is, so they show the new text with no change of their own.
- `PENDING` is regenerated by `uv run python scripts/gen_tool_docs_pending.py`;
  after a rebase that lands a tool rename or removal, rerun it before the
  guard can pass.

## 9. Testing patterns

- `tests/toolset/test_tool_docs.py` is the guard:
  - `test_render_doc_layout` pins the field order and the `Example:` line
    format (asserted equal to `render_description`'s own lines, so the two
    spellings cannot drift);
  - `test_builder_uses_the_registry` and `test_builder_rejects_two_sources`
    pin the builder contract against a stub doc;
  - `test_example_args_are_validated` pins that a broken happy-path example
    fails the build;
  - `test_every_tool_has_a_complete_doc_or_is_pending` checks every
    non-pending live tool has a complete doc (non-empty purpose and returns,
    `when` starting `Use when`, no `REST operation is needed`, at least one
    known error type, at least two examples with at least one error example,
    rendered length at most 2000, or 3000 for the three pinned
    workspace-creation tools);
  - `test_pending_lists_exactly_the_tools_without_docs` and
    `test_no_doc_for_a_tool_that_does_not_exist` pin `PENDING` against the
    registry in both directions (a renamed or removed tool's stale doc fails
    the build until it moves or goes);
  - `test_meta_tool_docs_follow_pending` applies the same rule to the three
    meta tools with the in-band error codes.
- The guard builds the live catalogue through
  `tests/docs/_live_toolsets.reserved_tools()` (every extra wired, the boot
  shape), so a tool that exists only on some installs is still a tool it must
  document.
- `tests/toolset/_desc_conformance.py` (`assert_tool_conforms`) still applies
  to every tool: a doc-rendered description satisfies the `Use when` and
  `Example:` anatomy it checks.
- The MCP prompt-budget test (`tests/mcp/test_meta_prompt_budget.py`) pins the
  meta descriptions' byte size and the core kit's (which includes
  `misc__inform_user`): keep the pilot docs inside those budgets.

## 10. Historical decisions

- **Why a registry instead of inline text.** The roughly 450 agent-facing
  descriptions were being rewritten (what the tool does, what it returns, what
  its errors mean, two or more examples). Rewriting them in place meant ten
  branches editing the same 40 toolset files; a registry gives each batch a
  separate file, gives every tool exactly one description source, and lets a
  guard fail the build when the registry and the catalogue drift (a stale doc
  for a renamed tool, a missing doc, a `PENDING` that went stale).
- **Why examples validate at build.** An example whose args drift from a later
  schema change is a description that teaches the model a call that fails;
  validating at catalogue build turns that into an import-time `ValueError`.
- **Why the validation-error example must fail the schema.** The three pilot
  tools whose only error is a `validation-error` (`hash`, `inform_user`,
  `uuid_v4`) demonstrate the error with the schema-invalid args that cause
  it (the handlers self-validate the raw args dict; there is no framework
  pre-validation for internal tools). The builder therefore enforces the
  reverse for that one spelling: an example whose `returns` starts with
  `error validation-error:` whose args pass the schema is refused, and every
  other example, including the other error examples, must pass the schema.
- **Why the 2000-character cap.** A bound agent sees every description of
  every tool in its context; the cap keeps one verbose tool from crowding the
  rest, and the guard enforces it per tool.
