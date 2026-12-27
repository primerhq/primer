from datetime import datetime, timezone

import pytest

from primer.model.envelope import RELAY_EVERY_TURN_KEY
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.autonomy import session_is_autonomous
from tests.conftest import _FakeStorageProvider
from tests.worker.test_run_principal_current_role import ADMIN_REF, _pool, _session, _user, _Workspace


def _mk(binding, autonomous=None):
    return WorkspaceSession(
        id="sess-x",
        workspace_id="ws-1",
        binding=binding,
        status=SessionStatus.CREATED,
        autonomous=autonomous,
        created_at=datetime.now(timezone.utc),
    )


def test_graph_binding_defaults_autonomous():
    s = _mk(GraphSessionBinding(graph_id="g1"))
    assert session_is_autonomous(s) is True


def test_agent_binding_defaults_interactive():
    s = _mk(AgentSessionBinding(agent_id="a1"))
    assert session_is_autonomous(s) is False


def test_explicit_flag_overrides_binding():
    # An agent running a self-driving loop is marked autonomous at create.
    s = _mk(AgentSessionBinding(agent_id="a1"), autonomous=True)
    assert session_is_autonomous(s) is True
    # A graph explicitly forced interactive (rare) honours the flag.
    g = _mk(GraphSessionBinding(graph_id="g1"), autonomous=False)
    assert session_is_autonomous(g) is False


@pytest.mark.parametrize(
    ("metadata", "checked"),
    [({}, True), ({RELAY_EVERY_TURN_KEY: True}, False)],
    ids=["a fired session", "a chat's conversation"],
)
async def test_a_conversation_with_a_person_gets_no_finish_check(monkeypatch, metadata, checked):
    """A trigger starts both kinds autonomous; in a chat the person is the check."""
    sp = _FakeStorageProvider()
    pool = await _pool(monkeypatch, sp, [])
    await _user(sp, "u-ada", "admin")

    driver = await pool._build_agent_executor(
        _session(ADMIN_REF, autonomous=True, metadata=metadata), _Workspace("ses-1"),
    )

    assert driver._executor._turn_is_autonomous() is checked
