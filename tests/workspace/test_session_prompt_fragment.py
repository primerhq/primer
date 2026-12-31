"""The workspace system prompt fragment tells the agent how to reach other sessions.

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
    assert "Marks: `[ ]` open, `[~]` in progress, `[!]` blocked, `[x]` done, `[-]` dropped." in text
    assert "Only `[x]` counts as done: an item whose text says it is finished is still open until you set its mark." in text
    assert "Your own list, when the work is long enough to need one, is `todos/ses-1.todo`. Only you change it." in text
    assert ("The list everyone here shares is `workspace.todo` at the root. When the user asks to add, show or finish a todo, use "
            "that one. The session named `main` looks after it; other sessions change only the item they work on.") in text
    assert "The wiki page `runbooks/maintain-todos` has the rules." in text


def test_a_session_with_a_parent_reads_how_to_reach_it_after_the_first_line():
    alone = workspace_system_prompt_fragment("ses-1")
    first, rest = alone.split("\n", 1)

    assert workspace_system_prompt_fragment("ses-1", "ses-0") == (
        f"{first}\n"
        "You were started by session `ses-0`, your parent. When you need a decision or an input from it, call message_session\n"
        "with session_id `ses-0` and your question as text, then end your turn.\n"
        "Its answer comes as a new user message that starts with [from session ses-0 (agent <agent_id>)].\n"
        "It sees when you finish, so do not send it a message only to say so.\n"
        f"{rest}"
    )
