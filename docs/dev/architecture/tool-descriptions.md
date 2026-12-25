# Tool descriptions

## 1. Purpose

Every agent-facing tool has one description. The model reads it to decide what the tool does, when to call it and how
to read the answer. The descriptions live in one registry, `primer/toolset/tool_docs/`. This page is its style guide.

The registry covers every tool this repo defines: the curated toolsets, the toolsets generated from REST routes, the
`workspace` session tools, the `client` tool and the three MCP meta tools. Tools an operator adds (MCP, Python) and
tools a caller attaches bring their own text.

## 2. Visual overview

```mermaid
flowchart LR
    D["tool_docs/<toolset_id>.py: DOCS"] --> R["doc_for, render_doc"]
    R --> B1["make_tool: curated toolsets"]
    R --> B2["route_tools: generated toolsets"]
    R --> B3["resolve_description: session tools"]
    R --> B4["META_TOOL_DESCRIPTIONS: MCP meta tools"]
    B1 & B2 & B3 & B4 --> T["Tool.description, Tool.examples"]
    T --> M["the model's tool list, the wiki reference pages"]
    C["common/tool_errors.py"] --> P["the workspace prompt, the MCP server's instructions"]
```

## 3. Public surface

- `primer/toolset/tool_docs/__init__.py`: `ToolDoc`, `ToolErrorDoc`, `doc_for`, `render_doc`, `validated_examples`,
  `resolve_description`, `all_docs`.
- `primer/toolset/tool_docs/<toolset_id>.py`: `DOCS: dict[str, ToolDoc]`, keyed by the bare tool id. The module name is
  the canonical toolset id. `system` is a package with one module per area; a tool id in two areas fails the import.
- `primer/common/tool_errors.py`: `COMMON_TOOL_ERRORS`, what the general error types mean.

`render_doc` writes the fields in this order, and leaves the `Errors:` line out when the doc has none:

    <purpose>

    Use when <when to use it, and which tool to use instead for the near miss>
    Returns: <what a successful call carries>
    Errors: <type> means <what it means here>; <type> means <...>
    Example: <compact json args> -> <result>

The rules:

- **Plain words.** No REST paths and no ticket or audit numbers.
- **Purpose** is one imperative sentence. **When** starts with `Use when`. **Returns** names the keys the handler emits.
- **Errors** only when they say more than `COMMON_TOOL_ERRORS`: a cause the agent would not guess, or what to do next.
  "The id does not exist" is not repeated per tool. Read the handler for the type it really answers.
- **Examples:** one is enough. Add another only for a call whose shape differs. Values look real, never `foo` or `123`.
- **One source.** A tool with a registry doc carries no inline text at its construction site; the builder raises.
- **Length.** At most 2,000 characters. `_LONG_DOC_CAPS` in the guard names the exceptions, whose field rules an agent
  needs before it calls. Cut examples first, then errors, never the purpose.

Some types have no general meaning, so a tool that answers one names it:

| Type | Meaning |
|---|---|
| `workspace-unreachable` | The workspace did not answer; its data is presumably intact. |
| `machine-offline` | The workspace's remote machine is not connected; nothing changed. |
| `unsupported-surface` | The call is not supported on the surface it was made from. |
| `sign-in-required` | An OAuth sign-in is missing; the answer carries the way to it. |
| `not-implemented` | This build has the name but not the operation. |
| `approval-required` | The call waits for a decision; it did not fail. |
| `hop-limit` | The chain of messages between sessions is too long. |
| `rate-limited` | The session sent too many messages; the answer says when to retry. |
| `tool-call-error` | The tool that `call_tool` ran failed itself. |
| `route-tool-*` | The generated REST call failed on the way: size, encoding, stream, recursion or no application. |

The MCP meta tools answer with their own codes: `tool_unavailable`, `access_denied`, `invalid_arguments`,
`tool_failed` and `invalid_cursor`.

## 4. How to add a new implementation

1. Read the handler: the keys a success returns, and the `error_type` of each refusal.
2. Add the `ToolDoc` to the toolset's module under `primer/toolset/tool_docs/`, keyed by the bare tool id.
3. Pass no inline `purpose`, `when` or `examples` at the construction site.

The guard fails while a tool has no doc.

## 5. Existing implementations

`misc__get_datetime` in `primer/toolset/tool_docs/misc.py` is a short one to copy.
`workspaces__create_workspace` in `workspaces.py` is a long one, with field rules per provider.

## 6. Wiring

- `doc_for` imports a toolset's module at its first use and remembers the result.
- `make_tool` (`primer/toolset/_describe.py`) and the generated build (`primer/api/route_tools.py`) take the rendered
  doc as the description. A generated tool restored from its blueprint reads its examples from the registry again.
- The model's descriptor and the session catalogue both resolve a `workspace` tool through `resolve_description`, so
  they cannot show two texts.
- `workspace_system_prompt_fragment` puts `COMMON_TOOL_ERRORS` into every workspace session's prompt, and
  `build_mcp_server` sends it as the server's instructions. A tool text may rely on one of the two being there.

## 7. Testing patterns

- `tests/toolset/test_tool_docs.py` is the guard. It builds the live catalogue with every optional part wired and
  checks both directions: every tool has a complete doc, and no doc names a tool that is gone.
- An example's arguments are checked against the tool's schema when the catalogue is built. An example that shows
  `error validation-error:` must fail the schema, every other one must pass it.
- `tests/mcp/test_meta_prompt_budget.py` limits the bytes of the meta tools and of the core kit.

## 8. Historical decisions

- **A registry, not inline text**, so a tool has exactly one description, and a renamed tool cannot keep an old one.
- **The general errors are said once.** Measured on 48 tasks with a small and a large model, leaving them out of each
  tool moved the number of right calls by at most one task, and it took 26% off the tool text.
- **A length cap**, because an agent carries the text of every tool it is given in its context.
