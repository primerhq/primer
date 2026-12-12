"""The Primer prompt (spec 2026-12-11, eight parts): the parts render in order, the manager
part only in the prime workspace, and the wiki entry point by role.

The prompt is rendered per run by the existing mechanism (``render_system_prompt_or_raw``
against the ``ExecutionContext``). The renderer is StrictUndefined and falls back to the RAW
joined prompt on any render error, so an unguarded reference (a ``ctx.identity.role`` read
when identity is None, a ``ctx.workspace_is_prime`` miss) would degrade the whole prompt to
raw template text. The branches are pinned here:

* the manager part renders only when ``workspace_is_prime`` is true (the flag the
  ``build_execution_context`` caller sets from ``SystemState.default_workspace_id``);
* the subagent prompt builder (the delegated-run site) computes the flag the same
  way, so a delegated run in the prime workspace renders the manager part and one
  in another workspace does not;
* the wiki entry point is ``start-here/admin`` (after ``start-here/user``) for an admin
  identity; every other identity (a normal user, a non-person initiator, no identity)
  is pointed at ``start-here/user`` and never at the admin page;
* neither branch leaves Jinja markers in the output (a degraded raw fallback would);
* the eight parts appear in spec order.
"""

from __future__ import annotations

import re

from primer.agent.prompt_render import render_system_prompt_or_raw
from primer.bootstrap.primer_defaults import PRIMER_PROMPT, primer_agent
from primer.model.graph import build_execution_context
from primer.model.principal import PrincipalRef


def _primer_prompt() -> list[str]:
    return list(PRIMER_PROMPT)


def _render(*, identity: PrincipalRef | None = None, prime: bool = False) -> str:
    return render_system_prompt_or_raw(
        _primer_prompt(),
        build_execution_context(
            surface="workspace",
            session_id="s",
            workspace_id="ws-1",
            identity=identity,
            workspace_is_prime=prime,
        ),
    )


def test_the_identity_part_states_what_primer_is():
    rendered = _render(identity=PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local"))
    assert "You are Primer, the main agent of this platform" in rendered


def test_the_primer_prompt_never_says_stop():
    """Long-horizon spec v1.1 decision 1: no form of the word stop, any
    identity variant (admin, user, non-person, none) and prime or not."""
    identities = (
        PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local"),
        PrincipalRef(type="user", id="p-2", display="Bo", role="user", source="local"),
        PrincipalRef(type="trigger", id="trg-9", display="nightly", role=None, source="internal"),
        None,
    )
    for identity in identities:
        for prime in (False, True):
            rendered = _render(identity=identity, prime=prime)
            assert re.search(r"(?i)\bstop", rendered) is None, identity


def test_the_primer_prompt_carries_the_long_horizon_character():
    rendered = _render(identity=PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local"))
    assert "You are an obsessive long-horizon planner and executor" in rendered
    assert "report the result plainly and briefly with the evidence that proves it" in rendered


def test_primer_runs_with_one_finish_check_and_no_cap():
    """Long-horizon spec v1.1 decisions 2 and 5: one finish check, no round cap."""
    agent = primer_agent("p")
    assert agent.turn_continuation_steps == 1
    assert agent.max_tool_turns is None


def test_the_eight_parts_render_in_order():
    rendered = _render(
        identity=PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local"),
        prime=True,
    )
    markers = [
        "You are Primer, the main agent of this platform",  # 1 character and method
        "Ada (person id p-1), role admin",  # 2 the person
        "Principles. One rule underlies how you think",  # 3 principles
        "Acting for the person.",  # 4 acting for the person
        "You can reach every tool on this platform",  # 5 tools
        "Knowledge. The platform wiki documents every feature",  # 6 knowledge and web
        "Workspaces and sessions. A workspace is a filesystem",  # 7 workspaces and sessions
        "You are in prime",  # 7's prime-only block
        "Runbooks and rules.",  # 8 runbooks and rules
        "Rules: a gated call parks until a person decides it",  # 8's rules
    ]
    positions = [rendered.index(m) for m in markers]
    assert positions == sorted(positions)
    assert "{%" not in rendered and "{{" not in rendered


def test_the_manager_part_renders_only_in_the_prime_workspace():
    identity = PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local")
    assert "you manage the other workspaces and sessions" in _render(identity=identity, prime=True)
    assert "you manage the other workspaces and sessions" not in _render(identity=identity, prime=False)


class _PrimeStateStorage:
    """A storage stub whose ``SystemState`` names one default workspace (the prime one)."""

    def __init__(self, default_workspace_id: str) -> None:
        self._default = default_workspace_id

    async def get_system_state(self):
        from types import SimpleNamespace

        return SimpleNamespace(default_workspace_id=self._default)


def _subagent_pair(workspace_id: str):
    from types import SimpleNamespace

    agent = SimpleNamespace(system_prompt=list(PRIMER_PROMPT), use_workspace_instructions=False)
    context = SimpleNamespace(
        prompt="do the task", workspace_id=workspace_id, chat_id=None,
        session_id=None, initiated_by=None,
    )
    return agent, context


async def test_the_subagent_prompt_renders_the_manager_part_in_the_prime_workspace():
    """A delegated run in the default workspace renders the manager part (spec 5)."""
    from primer.agent.invoke import _build_subagent_prompt

    agent, context = _subagent_pair("ws-prime")
    messages = await _build_subagent_prompt(
        agent=agent, context=context, storage_provider=_PrimeStateStorage("ws-prime"),
    )
    assert "you manage the other workspaces and sessions" in messages[0].parts[0].text


async def test_the_subagent_prompt_hides_the_manager_part_outside_the_prime_workspace():
    from primer.agent.invoke import _build_subagent_prompt

    agent, context = _subagent_pair("ws-other")
    messages = await _build_subagent_prompt(
        agent=agent, context=context, storage_provider=_PrimeStateStorage("ws-prime"),
    )
    assert "you manage the other workspaces and sessions" not in messages[0].parts[0].text


def test_the_wiki_entry_point_is_the_admin_page_for_an_admin():
    identity = PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local")
    rendered = _render(identity=identity)
    assert "Read start-here/admin after start-here/user" in rendered


def test_the_wiki_entry_point_is_the_user_page_for_a_user():
    identity = PrincipalRef(type="user", id="p-2", display="Bo", role="user", source="local")
    rendered = _render(identity=identity)
    assert "start-here/user" in rendered
    assert "start-here/admin" not in rendered


def test_the_wiki_entry_point_falls_back_to_the_user_page_without_a_role():
    # a non-person initiator (a trigger) and a run with no identity get the user page:
    # the admin page is rendered from the role, and no role is no admin.
    for identity in (
        PrincipalRef(type="trigger", id="trg-9", display="nightly", role=None, source="internal"),
        None,
    ):
        rendered = _render(identity=identity)
        assert "start-here/user" in rendered
        assert "start-here/admin" not in rendered
        assert "{%" not in rendered and "{{" not in rendered


def test_the_manager_part_renders_without_an_identity_in_prime():
    """A system or unattributed run in prime still gets the manager part: the flag is
    workspace-scoped, not identity-scoped."""
    rendered = _render(identity=None, prime=True)
    assert "you manage the other workspaces and sessions" in rendered
    assert "{%" not in rendered and "{{" not in rendered
