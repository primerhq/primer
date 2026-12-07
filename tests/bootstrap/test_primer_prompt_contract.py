"""The seeded prompts satisfy the core-kit contract clause by clause.

Prompt WORDING is expected to iterate. What may not drift is the contract:
the primer agent states its identity (the default agent and main entry
point), carries the guarded identity block (the person prompting, by role),
states its working pattern (do it yourself when small, delegate when
large), carries the manager part guarded on the prime workspace, walks the
discovery loop (search_tools, describe_tool, call_tool by scoped id),
grounds itself in the wiki, names the workspace file and exec tools and
when to use which, the web tools, the role-rendered wiki entry point and
the rules (gates park for a person, secrets are referenced only as
`${secret:NAME}` and never asked for, stop when done);
every grant the roster carries resolves to a real tool of the built-in
toolsets.
"""
from __future__ import annotations

import re

from primer.bootstrap.primer_defaults import (
    BUILDER_PROMPT,
    BUILDER_TOOLS,
    CORE_KIT_TOOLS,
    EXPLORER_PROMPT,
    EXPLORER_TOOLS,
    PRIMER_DESCRIPTION,
    PRIMER_EXTRA_TOOLS,
    PRIMER_IDENTITY_PROMPT_PART,
    PRIMER_PROMPT,
    PRIMER_TOOLS,
    PLANNER_PROMPT,
    PLANNER_TOOLS,
    SEEDED_AGENT_FACTORIES,
    TOOL_RUNNER_PROMPT,
    TOOL_RUNNER_TOOLS,
    builder_agent,
    primer_agent,
)
from tests.docs._live_toolsets import built_in_tools


def _primer_text() -> str:
    return "\n".join(PRIMER_PROMPT).lower()


def _builder_text() -> str:
    return "\n".join(BUILDER_PROMPT).lower()


def test_primer_states_its_identity() -> None:
    assert "you are primer, the default agent of this install and its main entry point" in _primer_text()


def test_primer_grounds_itself_in_the_wiki_first() -> None:
    text = _primer_text()
    assert all(w in text for w in ("wiki_read", "wiki_search", "call_tool"))


def test_primer_does_small_itself_and_delegates_large() -> None:
    text = _primer_text()
    assert "do the task yourself when it is small" in text
    assert "delegate when it is large" in text
    # follow-up through the session messaging tools
    assert "list_my_sessions" in text and "message_session" in text


def test_primer_names_the_discovery_loop() -> None:
    text = _primer_text()
    assert all(w in text for w in ("search_tools", "describe_tool", "call_tool", "scoped id"))


def test_primer_names_the_workspace_file_and_exec_tools() -> None:
    """The session file tools and the cross-workspace file tools, and when to use which."""
    text = _primer_text()
    for tool in (
        "workspace__ls", "workspace__read", "workspace__write", "workspace__edit",
        "workspace__glob", "workspace__grep", "workspace__exec",
    ):
        assert tool in text, tool
    assert "workspaces__read_workspace_file" in text


def test_primer_names_the_web_tools() -> None:
    text = _primer_text()
    assert "web__web_search" in text and "web__web_fetch" in text


def test_primer_treats_gates_as_person_decisions() -> None:
    text = _primer_text()
    assert "a gated call parks until a person decides it" in text
    assert "never retry a gated call" in text


def test_primer_never_asks_for_a_secret_value() -> None:
    text = _primer_text()
    assert "secrets are referenced only as ${secret:name}" in text
    assert "never ask for a secret's value" in text


def test_primer_stops_when_done() -> None:
    assert "stop when the task is done and report the result plainly" in _primer_text()


def test_the_identity_block_is_a_guarded_section() -> None:
    """The renderer is StrictUndefined with a raw fallback: an unguarded ctx.identity
    reference would degrade the whole prompt on a run with no identity."""
    assert PRIMER_IDENTITY_PROMPT_PART in PRIMER_PROMPT
    assert "{% if ctx.identity %}" in PRIMER_IDENTITY_PROMPT_PART
    assert "{% endif %}" in PRIMER_IDENTITY_PROMPT_PART


def test_the_manager_part_is_guarded_on_the_prime_workspace() -> None:
    manager = [p for p in PRIMER_PROMPT if "workspace_is_prime" in p]
    assert len(manager) == 1
    assert "{% if ctx.workspace_is_prime %}" in manager[0]
    assert "{% endif %}" in manager[0]


def test_the_wiki_entry_point_is_rendered_from_the_role() -> None:
    entry = [p for p in PRIMER_PROMPT if "start-here/admin" in p]
    assert len(entry) == 1
    assert "ctx.identity.role == 'admin'" in entry[0]
    assert "start-here/user" in entry[0]


def test_the_wiki_pages_the_prompt_names_exist() -> None:
    """Part 9 points runs at wiki pages: every page it names must exist in the checked-in wiki."""
    from tests.docs._wiki import repo_wiki

    named = set(re.findall(r"start-here/[a-z0-9-]+", " ".join(PRIMER_PROMPT)))
    assert named and sorted(p for p in named if p not in repo_wiki().pages) == []


def test_the_core_kit_is_the_base_grant() -> None:
    assert PRIMER_TOOLS == CORE_KIT_TOOLS + PRIMER_EXTRA_TOOLS
    for tools in (BUILDER_TOOLS, PLANNER_TOOLS, EXPLORER_TOOLS,
                  TOOL_RUNNER_TOOLS):
        assert tools == CORE_KIT_TOOLS
    assert not any(
        t.startswith(("crud__", "collections__", "search__"))
        for t in PRIMER_TOOLS + BUILDER_TOOLS
    )


def test_every_seeded_grant_is_a_real_tool() -> None:
    """The P1/P3 gate: every grant the roster ships resolves to a live tool."""
    live = built_in_tools()  # tests.docs._live_toolsets
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        for scoped in factory("p").tools:
            toolset, _, name = scoped.partition("__")
            assert name in live[toolset], (agent_id, scoped)


def test_the_seeded_rows_carry_the_prompts_and_grants() -> None:
    primer = primer_agent("llm-1--qwen")
    builder = builder_agent("llm-1--qwen")
    assert primer.system_prompt == list(PRIMER_PROMPT)
    assert builder.system_prompt == list(BUILDER_PROMPT)
    assert primer.tools == list(PRIMER_TOOLS)
    assert builder.tools == list(BUILDER_TOOLS)


def test_every_base_description_is_an_advertisement() -> None:
    """Does X. Use when Y. Returns Z. - the searchable surface."""
    from primer.bootstrap.primer_defaults import (
        BUILDER_DESCRIPTION,
        EXPLORER_DESCRIPTION,
        PLANNER_DESCRIPTION,
        TOOL_RUNNER_DESCRIPTION,
    )
    for name, desc in {
        "primer": PRIMER_DESCRIPTION,
        "builder": BUILDER_DESCRIPTION,
        "planner": PLANNER_DESCRIPTION,
        "explorer": EXPLORER_DESCRIPTION,
        "tool-runner": TOOL_RUNNER_DESCRIPTION,
    }.items():
        assert "Use when" in desc, name
        assert "Returns" in desc, name


def test_builder_knows_how_to_emit_a_graph() -> None:
    text = " ".join(BUILDER_PROMPT)
    assert "input_template" in text, (
        "the builder must know an agent node's input field by name"
    )
    assert "static" in text and "begin" in text.lower()


# ---- the specialist prompts ------------------------------------------------


def test_planner_grounds_its_plans_and_never_executes() -> None:
    text = "\n".join(PLANNER_PROMPT).lower()
    assert "wiki_search" in text
    assert "never execute" in text


def test_explorer_reads_but_never_mutates() -> None:
    text = "\n".join(EXPLORER_PROMPT).lower()
    assert "wiki_search" in text and "wiki_read" in text
    assert "never create, edit or delete" in text


def test_tool_runner_names_only_tools_it_has_seen() -> None:
    text = "\n".join(TOOL_RUNNER_PROMPT).lower()
    assert "wiki_search" in text
    assert "describe_tool" in text
    assert "never guess a tool id" in text


# ---- the self-repair sentence (spec 5.7) -----------------------------------


def test_primer_carries_the_diagnose_and_repair_sentence() -> None:
    """On an unexpected platform error in its own work, primer follows the
    diagnose-and-repair wiki runbook before it retries or gives up."""
    sentence = (
        "On an unexpected platform error in your own work, follow the "
        "runbooks/diagnose-and-repair wiki page before you retry or give up."
    )
    assert sentence in PRIMER_IDENTITY_PROMPT_PART
    assert sentence in "\n".join(PRIMER_PROMPT)
