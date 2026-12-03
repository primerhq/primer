"""The approvals page (pivot P4, task 15).

``approvals/policies`` is the admin home of the six approval-policy tools of the
``system`` toolset and carries the approval-types drift guard
(``tests.docs._wiki_specs.DRIFT_GUARDS``).
"""

from tests.docs._wiki_specs import PageSpec, scoped

SPECS = (
    PageSpec("approvals/policies", "Approval policies",
             "Admin: gate a tool behind a person, a rule or a judge model. How gates pause a turn and how a decision is made.",
             "feature", 1,
             audience="admin",
             tools=scoped("system", "list_tool_approval_policies get_tool_approval_policy create_tool_approval_policy update_tool_approval_policy delete_tool_approval_policy find_tool_approval_policies"),
             related=("start-here/roles-and-approvals", "sessions/control-a-session", "channels/reply-binding"),
             must=("approvers", "preview_args"),
             max_chars=12000),
)
