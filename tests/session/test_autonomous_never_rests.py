"""An autonomous session never rests WAITING after a turn.

A trigger or webhook one-shot (or a graph) has no person to answer it, and a WAITING row with ``turn_no >= 1`` holds a
``parallelism="skip"`` gate shut for ever. So a question ends it, and a reply left unfinished (``max_tokens`` under the
agent's own cap, ``content_filter``) ends it ``failed``.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.session.dispatch import _post_turn_status
from primer.trigger.subscribers import session_holds_skip_gate


@pytest.mark.parametrize("reason,agent_status,end", [
    ("stop", SessionStatus.WAITING, "completed"),       # the answer ended with "?": the executor set WAITING
    ("end_turn", SessionStatus.WAITING, "completed"),
    (None, SessionStatus.WAITING, "completed"),
    ("max_tokens", None, "failed"),
    ("max_tokens", SessionStatus.RUNNING, "failed"),
    ("max_tokens", SessionStatus.ENDED, "failed"),
    ("content_filter", None, "failed"),
    ("content_filter", SessionStatus.RUNNING, "failed"),
])
def test_autonomous_turn_ends_instead_of_resting(reason, agent_status, end):
    status, ended = _post_turn_status(reason, agent_status, autonomous=True)
    assert (status, ended) == (SessionStatus.ENDED, end)
    row = WorkspaceSession(id="s", workspace_id="w", binding=AgentSessionBinding(agent_id="a"), status=status,
                           created_at=datetime.now(timezone.utc), turn_no=1, autonomous=True)
    assert session_holds_skip_gate(row) is False


@pytest.mark.parametrize("reason", ["stop", "end_turn", "stop_sequence", "max_tokens", "content_filter", "tool_turn_cap", None, "x"])
@pytest.mark.parametrize("agent_status", [None, SessionStatus.WAITING, SessionStatus.RUNNING, SessionStatus.PAUSED, SessionStatus.ENDED])
def test_autonomous_never_returns_waiting(reason, agent_status):
    assert _post_turn_status(reason, agent_status, autonomous=True)[0] != SessionStatus.WAITING
