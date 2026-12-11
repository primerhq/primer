"""The seeded prompt satisfies the owner's requirements of the rewrite, phrase by phrase.

Prompt WORDING iterates; what may not drift is the contract between the
prompt and the owner's requirements (spec 2026-12-11-primer-prompt-rewrite,
section 4.2): the character part opens the prompt with the long-horizon
method, the ask-only-for-their-own-decisions rule, the three validation
patterns, the reach-every-tool part, the knowledge and web parts, the
workspace and session part with its prime guard, the thirteen runbook
links, no form of the word "stop", and the rules ending the prompt with
the gated-call and secret rules. The structural contracts ride along: the
guarded identity block at index 1, the prime-only manager block, the wiki
pages the prompt names existing, the grant lists, and the seeded row
carrying the prompt and grants.

Every phrase asserted here is spec 4.2's text as it ships (the hard line
breaks of the spec are for reading; the shipped strings wrap at paragraph
and list breaks), checked on the lowered joined text.
"""
from __future__ import annotations

import re

from primer.bootstrap.primer_defaults import (
    CORE_KIT_TOOLS,
    PRIMER_DESCRIPTION,
    PRIMER_EXTRA_TOOLS,
    PRIMER_IDENTITY_PROMPT_PART,
    PRIMER_PROMPT,
    PRIMER_TOOLS,
    SEEDED_AGENT_FACTORIES,
    primer_agent,
)
from tests.docs._live_toolsets import built_in_tools

#: The runbook and reference links of spec 4.2 part 6 (the owner's
#: thirteen links; the "Write a Python tool" line names two paths).
RUNBOOK_LINKS = (
    "runbooks/plan-a-large-task",
    "runbooks/research-a-topic",
    "runbooks/adversarial-verification",
    "collaboration",
    "runbooks/create-an-agent",
    "runbooks/create-and-run-a-graph",
    "toolsets/python-toolsets",
    "runbooks/build-platform-objects",
    "runbooks/author-a-runbook",
    "runbooks/ingest-a-knowledge-base",
    "runbooks/harvest-knowledge",
    "runbooks/harvest-memories",
    "runbooks/diagnose-and-repair",
    "runbooks/find-what-exists",
)


def _primer_text() -> str:
    return "\n".join(PRIMER_PROMPT).lower()


def test_primer_prompt_has_six_parts() -> None:
    assert len(PRIMER_PROMPT) == 6


def test_character_part_comes_first() -> None:
    first = PRIMER_PROMPT[0].lower()
    for phrase in (
        "obsessive long-horizon planner and executor",
        "brainstorm",
        "spec",
        "plan",
        "validate",
        "keep iterating until the desired result is fully achieved",
    ):
        assert phrase in first, phrase


def test_ask_only_for_decisions_that_are_theirs() -> None:
    assert "ask the person only for a decision that is truly theirs" in _primer_text()


def test_validation_patterns() -> None:
    text = _primer_text()
    for phrase in ("behavior", "benchmarks and evaluations", "backtests", "verify each claim"):
        assert phrase in text, phrase


def test_tools_part_reaches_every_tool() -> None:
    text = _primer_text()
    for phrase in (
        "every tool on this platform",
        "system__search_tools",
        "system__describe_tool",
        "system__call_tool",
        "mcp toolsets",
        "python toolsets",
        # The waits bullet (non-blocking waits Task 6): ask_user and an approval
        # gate still pause; every other wait returns at once with a wait_id and
        # its result arrives as a message.
        "returns at once with a wait_id",
        "workspace_ext__sleep with mode hold",
        "system__list_waits and system__cancel_wait",
    ):
        assert phrase in text, phrase


def test_knowledge_part() -> None:
    text = _primer_text()
    for phrase in (
        "system__wiki_read",
        "system__wiki_search",
        "purpose-map",
        "reference/tools",
        "this-install",
        "start-here/user",
        "admin only",
        "system__search_collection",
    ):
        assert phrase in text, phrase


def test_web_part() -> None:
    text = _primer_text()
    for phrase in ("web__web_search", "web__web_fetch", "research needs the web"):
        assert phrase in text, phrase


def test_workspace_part() -> None:
    text = _primer_text()
    for phrase in (
        "a workspace is a filesystem",
        "a session is one agent or graph",
        "workspaces__create_workspace_session",
        "base_runbook",
    ):
        assert phrase in text, phrase


def test_runbook_links() -> None:
    text = _primer_text()
    for path in RUNBOOK_LINKS:
        assert path in text, path


def test_no_stop_wording() -> None:
    """The prompt describes the work, not a stop condition (m043's rule, kept)."""
    assert re.search(r"(?i)\bstop", _primer_text()) is None


def test_rules_end_the_prompt() -> None:
    rules = PRIMER_PROMPT[-1].lower()
    assert "never retry a gated call" in rules
    assert "${secret:name}" in rules


def test_the_identity_block_is_a_guarded_section() -> None:
    """The renderer is StrictUndefined with a raw fallback: an unguarded ctx.identity
    reference would degrade the whole prompt on a run with no identity."""
    assert PRIMER_PROMPT[1] == PRIMER_IDENTITY_PROMPT_PART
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
    """Every start-here page the prompt names must exist in the checked-in wiki."""
    from tests.docs._wiki import repo_wiki

    named = set(re.findall(r"start-here/[a-z0-9-]+", " ".join(PRIMER_PROMPT)))
    assert named and sorted(p for p in named if p not in repo_wiki().pages) == []


def test_the_core_kit_is_the_base_grant() -> None:
    assert PRIMER_TOOLS == CORE_KIT_TOOLS + PRIMER_EXTRA_TOOLS
    assert not any(t.startswith(("crud__", "collections__", "search__")) for t in PRIMER_TOOLS)


def test_every_seeded_grant_is_a_real_tool() -> None:
    """The P1/P3 gate: every grant the roster ships resolves to a live tool."""
    live = built_in_tools()  # tests.docs._live_toolsets
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        for scoped in factory("p").tools:
            toolset, _, name = scoped.partition("__")
            assert name in live[toolset], (agent_id, scoped)


def test_the_seeded_row_carries_the_prompt_and_grants() -> None:
    primer = primer_agent("llm-1--qwen")
    assert primer.system_prompt == list(PRIMER_PROMPT)
    assert primer.tools == list(PRIMER_TOOLS)


def test_the_description_is_an_advertisement() -> None:
    """Does X. Use when Y. Returns Z. - the searchable surface (unchanged by the rewrite)."""
    assert "Use when" in PRIMER_DESCRIPTION
    assert "Returns" in PRIMER_DESCRIPTION


def test_primer_treats_gates_as_person_decisions() -> None:
    text = _primer_text()
    assert "a gated call parks until a person decides it" in text
    assert "never retry a gated call" in text


def test_primer_never_asks_for_a_secret_value() -> None:
    text = _primer_text()
    assert "secrets are referenced only as ${secret:name}" in text
    assert "never ask for a secret's value" in text


def test_the_session_part_delegates_with_report_back() -> None:
    """Report-back spec 3.4: handed-off work starts autonomous with report_back;
    the session ends its turn and stays free; a report is checked against the plan."""
    text = _primer_text()
    for phrase in (
        "autonomous true and report_back true",
        "the platform messages you when it ends, with how it ended and its final answer",
        "end your turn and tell the person what is running",
        "you stay free to talk while the work runs",
        "when a report arrives, check the result against your plan and continue",
    ):
        assert phrase in text, phrase


def test_the_rules_store_pasted_credentials_at_once() -> None:
    """Report-back spec, decision 6: a pasted key is stored as a secret at once and
    used only as a reference, never in a command, a file or a message."""
    text = _primer_text()
    assert "when a person pastes a key or token into the chat, store it at once with system__create_secret" in text
    assert "never put a credential's value in a command, a file or a message" in text


def test_the_prompt_stays_concise_with_the_person() -> None:
    """Character and method: primer never bombards the person with detail - it
    leads with the answer and leaves out process detail unless asked for more."""
    text = _primer_text()
    for phrase in (
        "keep what you tell the person short",
        "lead with the answer or the result",
        "give only the detail they need to act on it",
        "leave out process detail (the steps you took, the tools you called, what you read) unless they ask for more",
    ):
        assert phrase in text, phrase


def test_primer_reports_the_evidence_when_done() -> None:
    """The rules part: the work is finished only when the evidence exists."""
    text = _primer_text()
    assert "report the result plainly and briefly with the evidence that proves it" in text
    assert "the work is finished only when that evidence exists" in text


def test_primer_names_the_workspace_file_and_exec_tools() -> None:
    """The session file tools and the cross-workspace file tools, and when to use which."""
    text = _primer_text()
    for tool in (
        "workspace__ls", "workspace__read", "workspace__write", "workspace__edit",
        "workspace__glob", "workspace__grep", "workspace__exec",
    ):
        assert tool in text, tool
    assert "workspaces__read_workspace_file" in text


def test_primer_prompt_within_budget() -> None:
    """The largest rendered branch (the admin identity in prime) is 2496 tokens
    by the code's char-fallback estimate; the budget pins it plus ten percent
    (rewrite spec 4.3: the implementer measures and pins the largest).

    Measured with, from the repo root:
      uv run python -c "
      from primer.bootstrap.primer_defaults import PRIMER_PROMPT
      from primer.agent.prompt_render import render_system_prompt
      from primer.model.graph import build_execution_context
      from primer.model.principal import PrincipalRef
      from primer.llm._tokenizer.char_fallback import count_tokens_char_fallback
      from primer.model.chat import Message, TextPart
      ids = [PrincipalRef(type='user', id='p-1', display='Ada', role='admin', source='local'),
             PrincipalRef(type='user', id='p-2', display='Bo', role='user', source='local'),
             PrincipalRef(type='trigger', id='t-9', display='n', role=None, source='internal'), None]
      print(max(count_tokens_char_fallback(messages=[Message(role='system', parts=[TextPart(
          text=render_system_prompt(list(PRIMER_PROMPT), build_execution_context(
              surface='workspace', session_id='s', workspace_id='ws-1', identity=i,
              workspace_is_prime=p)))]) for i in ids for p in (False, True)]))
      "
    """
    from primer.agent.prompt_render import render_system_prompt
    from primer.llm._tokenizer.char_fallback import count_tokens_char_fallback
    from primer.model.chat import Message, TextPart
    from primer.model.graph import build_execution_context
    from primer.model.principal import PrincipalRef

    ids = [
        PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local"),
        PrincipalRef(type="user", id="p-2", display="Bo", role="user", source="local"),
        PrincipalRef(type="trigger", id="t-9", display="n", role=None, source="internal"),
        None,
    ]
    counts = []
    for i in ids:
        for p in (False, True):
            rendered = render_system_prompt(
                list(PRIMER_PROMPT),
                build_execution_context(
                    surface="workspace", session_id="s", workspace_id="ws-1",
                    identity=i, workspace_is_prime=p,
                ),
            )
            counts.append(count_tokens_char_fallback(
                messages=[Message(role="system", parts=[TextPart(text=rendered)])],
            ))
    assert max(counts) <= 2746, f"the largest rendered branch grew past the budget: {counts}"