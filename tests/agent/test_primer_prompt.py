"""The Primer prompt (spec 5): the ten parts render, the manager part only in the prime
workspace, and the wiki entry point by role.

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
* the wiki entry point is ``start-here/admin`` for an admin identity and ``start-here/user``
  for every other identity (a normal user, a non-person initiator, no identity);
* neither branch leaves Jinja markers in the output (a degraded raw fallback would);
* the ten parts appear in spec 5's order.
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
    assert "You are Primer, the default agent of this install and its main entry point" in rendered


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
    assert "You are an obsessive long-horizon worker" in rendered
    assert "report the result plainly, with the evidence that it is done" in rendered


def test_primer_runs_with_one_finish_check_and_no_cap():
    """Long-horizon spec v1.1 decisions 2 and 5: one finish check, no round cap."""
    agent = primer_agent("p")
    assert agent.turn_continuation_steps == 1
    assert agent.max_tool_turns is None


def test_the_ten_parts_render_in_order():
    rendered = _render(
        identity=PrincipalRef(type="user", id="p-1", display="Ada", role="admin", source="local"),
        prime=True,
    )
    markers = [
        "You are Primer, the default agent of this install",  # 1 identity
        "Ada (person id p-1), role admin",  # 2 the person
        "Do the task yourself when it is small",  # 3 working pattern
        "you manage the other workspaces and sessions",  # 4 manager (prime)
        "search_tools finds a tool from a few words",  # 5 finding and calling tools
        "wiki_search and wiki_read for the platform wiki",  # 6 knowledge
        "the workspace file and exec tools",  # 7 workspaces
        "web__web_search and web__web_fetch for information outside the install",  # 8 web
        "start-here/admin",  # 9 wiki entry point (admin)
        "Secrets are referenced only as ${secret:NAME}",  # 10 rules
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
    assert "start-here/admin" in rendered
    assert "start-here/user" not in rendered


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
