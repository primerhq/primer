"""The docs for the ``crud`` (builder) toolset: the agent and graph writes
the shared factory re-homes under this scope (``create_agent``,
``update_agent``, ``create_graph``, ``update_graph``; the same handler the
system toolset's twins run), the two trigger writes the trigger toolset
re-homes here (``create_trigger``, ``update_trigger``; the same handler
``primer/toolset/trigger.py`` builds), and the three python-toolset
management tools (``primer/toolset/_python_tools.py``).

Each doc is written from the handler: the returns and the error types are
what the handler really answers, and the example args validate against each
tool's args_schema at catalogue build. The agent and graph writes run the
same pre-write checks as the REST route.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "create_agent": ToolDoc(
        purpose="Create a new Agent from a full entity body; the stored row is returned.",
        when=(
            "Use when adding a new agent. A new agent's id is optional (omit "
            "it for a generated agent-<hex>); a sent id starts with a "
            "lowercase letter or digit and uses only lowercase letters, "
            "digits, hyphens and single underscores (two underscores in a "
            "row, ``__``, are the separator of a scoped tool id, "
            "``<toolset>__<tool>``), at most 63 characters. The description must not be "
            "blank: other agents find an agent by it. model.profile_id must name a stored "
            "profile the caller may use, and every tool id must name an existing toolset."
        ),
        returns="The stored Agent row; the caller is recorded as its owner.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing required fields, or fails the id, "
                    "description, profile or tool checks; nothing is stored"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="an agent with that id already exists; choose a different id",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the entity argument is missing",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage write failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "code-reviewer",
                        "description": "Reviews diffs",
                        "model": {"profile_id": "anthropic-1--claude-sonnet-4-6"},
                    }
                },
                returns="the stored Agent row",
            ),
            ToolExample(
                args={"entity": {"id": "code-reviewer"}},
                returns="error validation-error: the body is missing description and model",
            ),
        ),
    ),
    "update_agent": ToolDoc(
        purpose=(
            "Replace an existing Agent in full; pass the id and the whole "
            "entity (it replaces, does not patch)."
        ),
        when=(
            "Use when editing an agent; the body id must equal the path id "
            "and the caller needs full access to the row. An update cannot "
            "change the id; it keeps the create rule (lowercase letters, "
            "digits, hyphens and single underscores, two underscores in a "
            "row are the separator of a scoped tool id, at most 63 "
            "characters), and the description must not be blank: other "
            "agents find an agent by it. The pre-write checks run on what "
            "the body newly names: a profile the agent did not already "
            "have, or a toolset or tool id it newly names, must resolve."
        ),
        returns="The updated Agent row; the stored sharing is kept whatever the body sent.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no agent, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the path id, or the sharing "
                    "changed between the read and the write; reload and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body fails the model or the pre-write checks (a "
                    "newly named profile or tool is missing, or the "
                    "description goes blank)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level below full on the row",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the id or the entity argument is missing",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "code-reviewer",
                    "entity": {
                        "id": "code-reviewer",
                        "description": "Reviews diffs and links them to issues",
                        "model": {"profile_id": "anthropic-1--claude-sonnet-4-6"},
                    },
                },
                returns="the updated Agent row",
            ),
            ToolExample(
                args={"id": "code-reviewer", "entity": {"id": "code-reviewer"}},
                returns="error validation-error: the body is missing description and model",
            ),
        ),
    ),
    "create_graph": ToolDoc(
        purpose="Create a new Graph from a full entity body; the stored row is returned.",
        when=(
            "Use when adding a new graph. A new graph's id is optional (omit "
            "it for a generated graph-<hex>); a sent id must be a slug of "
            "lowercase letters, digits, dots, hyphens and underscores. Every "
            "agent node that names a profile_id must name a stored profile "
            "the caller may use; the same check runs on an update for the "
            "profiles it newly names."
        ),
        returns=(
            "The stored Graph row; the caller is recorded as its owner. An "
            "empty or partial node and edge set is a valid draft: the graph "
            "persists but is not runnable until its nodes and edges satisfy "
            "the runnability rules."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing required fields, the id is not a "
                    "valid slug, or an agent node names a profile that is "
                    "missing or unusable; nothing is stored"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a graph with that id already exists; choose a different id",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the entity argument is missing",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage write failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "incident-pipeline",
                        "description": "Begin to End",
                        "nodes": [
                            {"kind": "begin", "id": "begin"},
                            {"kind": "end", "id": "end"},
                        ],
                        "edges": [{"kind": "static", "from_node": "begin", "to_node": "end"}],
                    }
                },
                returns="the stored Graph row",
            ),
            ToolExample(
                args={"entity": {"id": "incident-pipeline"}},
                returns="error validation-error: the body is missing description",
            ),
        ),
    ),
    "update_graph": ToolDoc(
        purpose=(
            "Replace an existing Graph in full; pass the id and the whole "
            "entity (it replaces, does not patch)."
        ),
        when=(
            "Use when editing a graph; the body id must equal the path id "
            "and the caller needs full access to the row. An update cannot "
            "change the id. The pre-write profile check runs on the agent "
            "nodes the body newly names."
        ),
        returns="The updated Graph row; the stored sharing is kept whatever the body sent.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no graph, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the path id, or the sharing "
                    "changed between the read and the write; reload and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body fails the model, the id is not a valid slug, "
                    "or a newly named agent-node profile is missing or "
                    "unusable"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level below full on the row",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the id or the entity argument is missing",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "incident-pipeline",
                    "entity": {
                        "id": "incident-pipeline",
                        "description": "Begin to triage to End",
                        "nodes": [
                            {"kind": "begin", "id": "begin"},
                            {"kind": "end", "id": "end"},
                        ],
                        "edges": [{"kind": "static", "from_node": "begin", "to_node": "end"}],
                    },
                },
                returns="the updated Graph row",
            ),
            ToolExample(
                args={"id": "incident-pipeline", "entity": {"id": "incident-pipeline"}},
                returns="error validation-error: the body is missing description",
            ),
        ),
    ),
    "create_trigger": ToolDoc(
        purpose=(
            "Create a new trigger: a delayed, scheduled (cron), webhook or "
            "channel-bound rule that starts a run when it fires."
        ),
        when=(
            "Use when a run must start on a schedule, a webhook post or a "
            "channel event. The slug must be unique (a duplicate answers "
            "with its own in-band trigger_slug_conflict type): a lowercase "
            "letter, then lowercase letters, digits or hyphens (2 to 64 "
            "characters); a bad cron or timezone answers in-band as "
            "cron_invalid or timezone_invalid. A channel-bound config must "
            "name a channel the caller can read; a webhook config's token "
            "is always minted by the server."
        ),
        returns=(
            "The stored Trigger row: slug, name, config and enabled, plus "
            "the server-set fields (id, next_fire_at, owner, and for a "
            "webhook the minted token)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the arguments do not match: the slug pattern, the config shape, or a missing field",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="a channel provider or channel the config references does not exist",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller cannot read the channel a channel-bound config references",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "slug": "nightly-digest",
                    "name": "Nightly digest",
                    "config": {"kind": "delayed", "fire_at": "2026-12-05T02:00:00Z"},
                },
                returns=(
                    'the stored trigger: {"id":"tr-9f2c4a7e1b03","slug":"nightly-digest",'
                    '"name":"Nightly digest","enabled":true}'
                ),
            ),
            ToolExample(
                args={
                    "slug": "Nightly_Digest",
                    "name": "Nightly digest",
                    "config": {"kind": "delayed", "fire_at": "2026-12-05T02:00:00Z"},
                },
                returns="error validation-error: the slug must be a lowercase letter, then lowercase letters, digits or hyphens",
            ),
        ),
    ),
    "update_trigger": ToolDoc(
        purpose=(
            "Update an existing trigger: its name, description, enabled "
            "flag or config."
        ),
        when=(
            "Use when changing a trigger without deleting and re-creating "
            "it; the caller needs full access to the trigger, and a kind "
            "change is refused in-band as trigger_kind_immutable."
        ),
        returns="The updated Trigger row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the arguments do not match the schema",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="a channel the new config references does not exist (an unknown trigger id answers with its own in-band trigger_not_found type)",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller holds no full access to the trigger, or "
                    "cannot read the channel a new config references"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the sharing changed while the update was written; reload it and retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "tr-9f2c4a7e1b03", "enabled": False},
                returns=(
                    'the updated trigger: {"id":"tr-9f2c4a7e1b03","slug":"nightly-digest",'
                    '"enabled":false}'
                ),
            ),
            ToolExample(
                args={"enabled": False},
                returns="error validation-error: the id is required",
            ),
        ),
    ),
    "create_python_toolset": ToolDoc(
        purpose=(
            "Register a python module as a toolset: every @primer_tool "
            "function in the source becomes a callable tool under the new "
            "toolset id."
        ),
        when=(
            "Use when a capability is easier to express as a python "
            "function than to assemble from existing tools; the caller "
            "needs the admin role. Every @primer_tool function needs a "
            "docstring with a Use when line and a documented entry per "
            "argument, or the source does not register. The toolset id must "
            "not be a reserved scope id."
        ),
        returns=(
            "{ok, toolset_id, tools}: on success the stored toolset id and "
            "one entry per derived tool (yields says whether it pauses the "
            "turn, timeout_seconds its wall-clock ceiling, args the list of "
            "its argument names, not a schema); when the source does not "
            "register, ``{ok: false, error, field, lineno}`` (a result, not "
            "an error) and nothing is stored."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the arguments do not match the schema",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the toolset id is reserved (a built-in scope) and cannot be created",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "toolset_id": "csv-extras",
                    "source": (
                        "from primer import primer_tool\n\n"
                        "@primer_tool\ndef to_csv(rows):\n"
                        '    """Render rows as csv. Use when the caller wants csv text."""\n'
                        "    import csv, io\n"
                        "    buf = io.StringIO()\n"
                        "    csv.DictWriter(buf, fieldnames=list(rows[0])).writeheader()\n"
                        "    return buf.getvalue()\n"
                    ),
                },
                returns=(
                    "``{ok: true, toolset_id, tools: [{id, yields, "
                    "timeout_seconds, args}]}``"
                ),
            ),
            ToolExample(
                args={"toolset_id": "csv-extras"},
                returns="error validation-error: the source is required",
            ),
        ),
    ),
    "update_python_toolset_source": ToolDoc(
        purpose=(
            "Replace the source of an existing python toolset; its tools "
            "are re-derived and the cached adapter is evicted."
        ),
        when=(
            "Use when the caller has the admin role and a python toolset's "
            "functions must change. The id must name a python toolset: an "
            "id that is not a Python toolset returns ``type=validation-error``, "
            "and an unknown or unreadable id returns "
            "``{ok: false, error: not-found}``. When the new source differs "
            "from the stored one, source_version goes up by one, and a call "
            "parked in one of the toolset's tools no longer resumes: when "
            "it is answered, it ends with an error that names both "
            "versions, and the answer is not applied. The same source keeps "
            "the version, so a parked call still resumes."
        ),
        returns=(
            "{ok, toolset_id, source_version, tools}: the new source "
            "version (it moves only when the source moved) and the "
            "re-derived tools (yields, timeout_seconds, args the list of "
            "its argument names); when the source does not register, "
            "``{ok: false, error, field, lineno}`` (a result, not an error) "
            "and nothing is stored."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the arguments do not match, or the toolset is not a Python toolset",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds no full access to the toolset row",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the sharing changed while the update was written; reload it and retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "toolset_id": "csv-extras",
                    "source": (
                        "from primer import primer_tool\n\n"
                        "@primer_tool\ndef to_csv(rows):\n"
                        '    """Render rows as csv. Use when the caller wants csv text."""\n'
                        "    import csv, io\n"
                        "    buf = io.StringIO()\n"
                        "    csv.DictWriter(buf, fieldnames=list(rows[0])).writeheader()\n"
                        "    return buf.getvalue()\n"
                    ),
                },
                returns=(
                    "``{ok: true, toolset_id, source_version, tools: [{id, "
                    "yields, timeout_seconds, args}]}``"
                ),
            ),
            ToolExample(
                args={"toolset_id": "csv-extras"},
                returns="error validation-error: the source is required",
            ),
        ),
    ),
    "list_python_tools": ToolDoc(
        purpose=(
            "List the tools a python toolset's stored source derives, "
            "without storing anything."
        ),
        when=(
            "Use when inspecting what a python toolset exposes before "
            "calling its tools, including whether each tool yields and what "
            "arguments it takes; it only reads. An id that is not a Python "
            "toolset returns ``type=validation-error``; an unknown or "
            "unreadable id returns ``{ok: false, error: not-found}``, and a "
            "stored source that no longer registers returns "
            "``{ok: false, error}``."
        ),
        returns=(
            "{ok, toolset_id, tools}: one entry per derived tool (yields "
            "says whether it pauses the turn, timeout_seconds its "
            "wall-clock ceiling, args the list of its argument names, not a "
            "schema)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the arguments do not match, or the toolset is not a Python toolset",
            ),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "csv-extras"},
                returns=(
                    "``{ok: true, toolset_id, tools: [{id, yields, "
                    "timeout_seconds, args}]}``"
                ),
            ),
            ToolExample(
                args={},
                returns="error validation-error: the toolset_id is required",
            ),
        ),
    ),
}
