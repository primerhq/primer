"""The workspace system prompt fragment tells the agent how to reach other sessions (pivot P3, plan task 8; design 6.2).

Every session agent gets the fragment; the two sentences it adds name the two messaging tools, the file-over-message rule, and how to read a
peer message's ``[from session <id> (agent <agent_id>)]`` prefix (it is the other session's agent, not the user). The fragment is a function of
the session id alone, so the test renders it directly.
"""

from primer.common.tool_errors import COMMON_TOOL_ERRORS
from primer.workspace.session import workspace_system_prompt_fragment


def test_the_fragment_tells_the_agent_how_to_reach_other_sessions():
    text = " ".join(workspace_system_prompt_fragment("ses-1").split())
    assert ("You can see other sessions in this workspace with list_my_sessions and message one with message_session. "
            "Use files for large outputs, messages for coordination.") in text
    assert "A user message that starts with [from session <id> (agent <agent_id>)] was sent by the agent in that session, not by the user." in text
    assert "Use `.state/shared/` to coordinate if you need to." in text
    assert "session `ses-1`" in text


def test_the_fragment_explains_the_errors_every_tool_can_answer():
    text = workspace_system_prompt_fragment("ses-1")
    assert text.count(COMMON_TOOL_ERRORS) == 1
    assert "not-found = no row with that id, or you hold no access to it" in COMMON_TOOL_ERRORS


def test_the_fragment_keeps_the_sessions_own_list_apart_from_the_shared_one():
    text = " ".join(workspace_system_prompt_fragment("ses-1").split())
    assert "store it at `.state/sessions/ses-1/todos.json`" in text
    assert ("That file is for your own steps. The list the user shares with every session here is `todos.md` at the workspace root: "
            "when the user asks to add, show or finish a todo, use that file.") in text
    assert "The wiki page `runbooks/maintain-todos` has the steps." in text
