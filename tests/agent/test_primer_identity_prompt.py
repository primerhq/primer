"""The Primer identity block and the render matrix of the rewritten prompt.

The block is a guarded Jinja section rendered per run by the existing
mechanism (``render_system_prompt`` against the ``ExecutionContext``). The
renderer is StrictUndefined and falls back to the RAW joined prompt on any
render error, so an unguarded ``ctx.identity`` reference in a run whose
identity is None (a system or unattributed run) would degrade the whole
prompt to raw template text. The matrix pins the contract:

* every identity branch (admin user, normal user, non-person actor, none)
  times prime and non-prime renders with no Jinja marker left in the output
  (a degraded raw fallback would leave them);
* the prime-only management block ("You are in prime") appears in prime and
  nowhere else;
* the normal user's branch names the wiki's admin marks (the "Admin only"
  step marker, "needs an admin") and names diagnose-and-repair only as
  needing an admin, never as a flow to run (every read in it needs the
  admin role);
* the admin's branch reads start-here/admin;
* neither branch leaves Jinja markers in the output.

``ctx.identity`` is the session initiator's persisted projection
(``PrincipalRef``, sourced from the session's ``initiated_by``): the block
documents it as initiator-not-speaker; per-turn speaker tracking is an
extension, not M1.
"""

from __future__ import annotations

import pytest

from primer.agent.prompt_render import render_system_prompt, render_system_prompt_or_raw
from primer.bootstrap.primer_defaults import PRIMER_PROMPT
from primer.model.graph import build_execution_context
from primer.model.principal import PrincipalRef

_ADMIN = PrincipalRef(type="user", id="person-1", display="Ada", role="admin", source="local")
_USER = PrincipalRef(type="user", id="person-2", display="Bo", role="user", source="local")
_TRIGGER = PrincipalRef(type="trigger", id="trg-9", display="nightly", role=None, source="internal")
_IDENTITIES = [_ADMIN, _USER, _TRIGGER, None]
_ID_NAMES = ["admin", "user", "non-person", "none"]


def _primer_prompt() -> list[str]:
    return list(PRIMER_PROMPT)


def _ctx(identity, prime: bool):
    return build_execution_context(
        surface="workspace", session_id="s", workspace_id="ws-1",
        identity=identity, workspace_is_prime=prime,
    )


@pytest.mark.parametrize("identity", _IDENTITIES, ids=_ID_NAMES)
@pytest.mark.parametrize("prime", [False, True])
def test_every_branch_renders_without_fallback(identity, prime):
    """render_system_prompt RAISES on a render error (no raw fallback): every
    identity branch times prime renders, and no Jinja marker survives."""
    rendered = render_system_prompt(_primer_prompt(), _ctx(identity, prime))
    assert "{%" not in rendered and "{{" not in rendered and "{#" not in rendered


def test_prime_block_only_in_prime():
    for identity in _IDENTITIES:
        assert "You are in prime" in render_system_prompt(_primer_prompt(), _ctx(identity, True))
        assert "You are in prime" not in render_system_prompt(_primer_prompt(), _ctx(identity, False))


def test_user_branch_names_admin_marks():
    """The normal user's branch: the wiki's admin marks are named (the audience
    marker and the step marker, 'needs an admin'), and diagnose-and-repair is
    named only as needing an admin, never as a flow to run."""
    rendered = render_system_prompt(_primer_prompt(), _ctx(_USER, False))
    assert "admin only" in rendered.lower()
    assert "needs an admin" in rendered
    assert "follow runbooks/diagnose-and-repair" not in rendered


def test_admin_branch_reads_admin_entry():
    rendered = render_system_prompt(_primer_prompt(), _ctx(_ADMIN, False))
    assert "start-here/admin" in rendered


def test_the_identity_block_renders_the_person_and_the_admin_role():
    rendered = render_system_prompt_or_raw(_primer_prompt(), _ctx(_ADMIN, False))
    assert "Ada (person id person-1), role admin" in rendered
    assert "They are an admin: they may configure the platform through you" in rendered
    assert "They are a normal user" not in rendered
    assert "No identity is recorded" not in rendered
    # a degraded raw fallback leaves the Jinja markers in the prompt
    assert "{%" not in rendered and "{{" not in rendered


def test_the_identity_block_renders_the_normal_user_role():
    rendered = render_system_prompt_or_raw(_primer_prompt(), _ctx(_USER, False))
    assert "Bo (person id person-2), role user" in rendered
    assert "They are a normal user" in rendered
    assert "They are an admin" not in rendered
    assert "{%" not in rendered and "{{" not in rendered


def test_the_identity_block_renders_the_no_identity_branch():
    rendered = render_system_prompt_or_raw(_primer_prompt(), _ctx(None, False))
    assert "No identity is recorded for this run" in rendered
    assert "They are an admin" not in rendered
    assert "They are a normal user" not in rendered
    # the raw fallback is what this branch prevents: no template markers survive
    assert "{%" not in rendered and "{{" not in rendered


def test_the_identity_block_renders_a_non_user_initiator():
    """A trigger or token initiator is not a person: the block says so."""
    rendered = render_system_prompt_or_raw(_primer_prompt(), _ctx(_TRIGGER, False))
    assert "initiated by a trigger named nightly (id trg-9)" in rendered
    assert "No identity is recorded" not in rendered
    # a non-user initiator gets no role statement at all
    assert "They are a normal user" not in rendered
    assert "They are an admin" not in rendered
    assert "{%" not in rendered and "{{" not in rendered


def test_the_rest_of_the_primer_prompt_is_untouched_by_the_block():
    """The block adds its section; the rest of the prompt renders through."""
    rendered = render_system_prompt_or_raw(_primer_prompt(), _ctx(_ADMIN, True))
    assert "You are Primer, the main agent of this platform" in rendered
    assert "search_tools" in rendered
    assert "call_tool" in rendered


def test_an_unguarded_identity_reference_degrades_to_the_raw_prompt():
    """The regression this block prevents: StrictUndefined miss -> raw fallback.

    An unguarded ``{{ ctx.identity.id }}`` in a no-identity run raises a
    render error; ``render_system_prompt_or_raw`` then returns the RAW joined
    prompt (Jinja markers intact) instead of the rendered text.
    """
    unguarded = ["{{ ctx.identity.id }} is prompting"]
    rendered = render_system_prompt_or_raw(unguarded, _ctx(None, False))
    assert rendered == unguarded[0]  # the raw fallback, unrendered