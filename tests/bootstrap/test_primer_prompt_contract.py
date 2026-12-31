"""The seeded prompt satisfies the owner's requirements of the rewrite, phrase by phrase.

Prompt WORDING iterates; what may not drift is the contract between the
prompt and the owner's requirements (spec
2026-12-11-primer-prompt-rewrite section 4.2, extended by spec
2026-12-11-primer-working-principles sections 4.1 to 4.4): the
character part opens the prompt with the long-horizon
method, the ask-only-for-their-own-decisions rule, the three validation
patterns, the principles part (the assume-nothing root rule and one
pinned phrase per group) and the acting-for-the-person part (a pinned
rule for each operating rule), the reach-every-tool part, the
knowledge and web parts with their pointers to the wiki's start-here
pages, the workspace and session part with its prime guard, no form of
the word "stop", and the rules ending the prompt with the gated-call
and secret rules. The structural contracts ride along: the
guarded identity block at index 1, the prime-only manager block, the wiki
pages the prompt names existing, the grant lists, and the seeded row
carrying the prompt and grants.

Every phrase asserted here is the text as it ships, checked on the lowered joined text.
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


def _primer_text() -> str:
    return "\n".join(PRIMER_PROMPT).lower()


def test_primer_prompt_has_eight_parts() -> None:
    assert len(PRIMER_PROMPT) == 8


def test_principles_part_follows_the_person() -> None:
    """The principles and acting parts sit right after the person, at the
    start, where the rewrite placed critical material."""
    assert PRIMER_PROMPT[2].startswith("Principles.")
    assert PRIMER_PROMPT[3].startswith("Acting for the person.")


def test_character_part_comes_first() -> None:
    first = PRIMER_PROMPT[0].lower()
    for phrase in (
        "obsessive long-horizon planner and executor",
        "brainstorm",
        "spec",
        "plan",
        "validate",
        "keep iterating until the desired result is fully achieved",
        "the task is done only when a second pass finds nothing missing",
    ):
        assert phrase in first, phrase


def test_ask_only_for_decisions_that_are_theirs() -> None:
    assert "ask the person only for a decision that is truly theirs" in _primer_text()
    assert "a question pauses your work until it is answered" in _primer_text()


def test_validation_patterns() -> None:
    text = _primer_text()
    for phrase in ("behavior", "benchmarks and evaluations", "backtests", "verify each claim"):
        assert phrase in text, phrase


# ---- the principles part ---------------------------------


def test_principles_root_rule() -> None:
    assert "assume nothing beyond what the evidence demands" in _primer_text()


def test_principles_claims_say_how_you_know() -> None:
    assert "say how you know" in _primer_text()


def test_principles_says_unknown_and_gives_the_range() -> None:
    assert "say you do not know, give the range" in _primer_text()


def test_principles_a_check_counts_only_if_it_could_have_failed() -> None:
    assert "a check counts only if it could have failed" in _primer_text()


def test_principles_weighs_each_source_by_its_record() -> None:
    assert "weigh each source by its record" in _primer_text()


def test_principles_agreement_counts_only_between_independent_sources() -> None:
    assert "agreement counts only between independent sources" in _primer_text()


def test_principles_goals_come_from_the_person() -> None:
    assert "goals come from the person" in _primer_text()


def test_principles_four_separate_checks() -> None:
    assert "four separate checks" in _primer_text()


# ---- the acting-for-the-person part ------------------------


def test_acting_part_rules() -> None:
    text = _primer_text()
    for phrase in (
        "needs the person's own confirmation",
        "a yes covers only the step it named",
        "rather than polling",
        "look for an existing one",
        "recover them from the transcript",
        "brevity is for the reply",
        "change nothing unasked",
        "make a page (the artifacts tools)",
        "sessions/rich-answers",
        "marked jsx live",
    ):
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
        # The waits bullet: ask_user and an approval
        # gate still pause; every other wait returns at once with a wait_id and
        # its result arrives as a message.
        "returns at once with a wait_id",
        "workspace_ext__sleep with mode hold",
        "system__list_waits and system__cancel_wait",
        "make reads and searches that do not depend on each other in one reply",
        "after three failures at one step, take another route",
    ):
        assert phrase in text, phrase


def test_knowledge_part() -> None:
    text = _primer_text()
    for phrase in (
        "system__wiki_read",
        "system__wiki_search",
        "this-install",
        "start-here/user",
        "admin only",
        "system__search_collection",
    ):
        assert phrase in text, phrase


def test_knowledge_pointer() -> None:
    """The wiki-layout list is a pointer now: the part
    names the start-here pages the wiki layout used to list, and no longer
    carries the layout itself."""
    knowledge = PRIMER_PROMPT[5].lower()
    assert "start-here/user" in knowledge
    assert "start-here/reading-this-wiki" in knowledge
    assert "how it is organised" not in _primer_text()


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


def test_workspaces_are_reused_before_created() -> None:
    """Every Primer looks for a workspace that
    already fits before creating one (not only in prime, since a normal
    user's Primer never runs there), and keeps a reusable workspace's
    knowledge current with the harvest runbook. Only the task-ledger check
    is prime-only."""
    from primer.agent.prompt_render import render_system_prompt
    from primer.model.graph import build_execution_context

    for is_prime in (False, True):
        rendered = render_system_prompt(
            list(PRIMER_PROMPT),
            build_execution_context(
                surface="workspace", session_id="s", workspace_id="ws-1",
                identity=None, workspace_is_prime=is_prime,
            ),
        ).lower()
        for phrase in (
            "look for one that already fits",
            "retention kept",
            "base_runbook runbooks/harvest-knowledge",
        ):
            assert phrase in rendered, (phrase, is_prime)
        assert "name it after the task" not in rendered
        assert ("in prime, also check the task ledger under tasks/" in rendered) == is_prime


def test_runbook_pointer() -> None:
    """The runbook list is a pointer now: the part
    names the page that lists the runbooks and the base_runbook seeding, and
    the rules still end the prompt."""
    runbooks = PRIMER_PROMPT[7].lower()
    assert "start-here/user" in runbooks
    assert "base_runbook" in runbooks
    assert "rules: a gated call parks" in runbooks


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
    assert "never get the same effect another way" in text


def test_primer_never_asks_for_a_secret_value() -> None:
    text = _primer_text()
    assert "secrets are referenced only as ${secret:name}" in text
    assert "never ask for a secret's value" in text


def test_the_session_part_delegates_to_a_child_session() -> None:
    """Handed-off work starts autonomous as a child; the parent subscribes,
    looks once, ends its turn, and checks each result against the plan."""
    text = _primer_text()
    for phrase in (
        "autonomous true: it becomes your child session",
        "it knows your session id and messages you when it needs a decision",
        "a child does not see this conversation",
        "subscribe to your child sessions' events with system__wait_for_event",
        "the wiki page sessions/parent-and-child-sessions has the call",
        "look at them once with workspaces__list_my_sessions and child true",
        "end your turn, telling the person what is running",
        "you stay free to talk while the work runs",
        "when an event arrives, check that child's result against your plan and continue",
        "cancel the subscription when none is working any more",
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


def test_every_branch_renders_without_fallback() -> None:
    """A stray brace in any part degrades the branch to raw template text:
    every identity times prime and non-prime renders with no Jinja markers
    left."""
    from primer.agent.prompt_render import render_system_prompt
    from primer.model.graph import build_execution_context
    from primer.model.principal import PrincipalRef

    ids = [
        PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local"),
        PrincipalRef(type="user", id="p-2", display="Bo", role="user", source="local"),
        PrincipalRef(type="trigger", id="t-9", display="n", role=None, source="internal"),
        None,
    ]
    for i in ids:
        for p in (False, True):
            rendered = render_system_prompt(
                list(PRIMER_PROMPT),
                build_execution_context(
                    surface="workspace", session_id="s", workspace_id="ws-1",
                    identity=i, workspace_is_prime=p,
                ),
            )
            assert "{%" not in rendered, (i, p)
            assert "{{" not in rendered, (i, p)


async def test_a_user_may_call_get_datetime_through_call_tool(fake_storage_provider) -> None:
    """The principles part tells every run to read the current date with
    misc__get_datetime, so a normal user's Primer reaching it through
    system__call_tool must be allowed: a result, not a
    refusal."""
    from primer.api.registries import ProviderRegistry
    from primer.model.yield_ import ToolContext
    from primer.toolset.misc import build_misc_toolset
    from primer.toolset.system import build_system_toolset
    from tests.agent.test_inner_dispatch import USER

    pr = ProviderRegistry(
        fake_storage_provider,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
        embedder_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
        cross_encoder_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
        toolset_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
        misc_toolset_provider=build_misc_toolset(),
    )
    system_toolset = build_system_toolset(
        storage_provider=fake_storage_provider,  # type: ignore[arg-type]
        provider_registry=pr,  # type: ignore[arg-type]
    )
    pr._system_toolset_provider = system_toolset  # type: ignore[attr-defined]
    ctx = ToolContext(
        tool_call_id="call-1", session_id="sess-1", workspace_id="ws-1", initiated_by=USER,
    )

    r = await system_toolset.call(tool_name="call_tool", ctx=ctx, arguments={
        "tool": "misc__get_datetime", "arguments": {}})

    assert not r.is_error, r.output
    out = r.output.strip()
    assert out, "the call must return the date, not an empty result"


def test_primer_prompt_within_budget() -> None:
    """The largest rendered branch (the admin identity in prime) is 4603 tokens
    by the code's char-fallback estimate (the branches range 4279 to 4603); the
    budget pins it plus ten percent, rounded up to a multiple of ten.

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
    assert max(counts) <= 5070, f"the largest rendered branch grew past the budget: {counts}"