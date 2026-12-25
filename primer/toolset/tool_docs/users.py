"""Docs for the ``users`` toolset: the user lookup the share dialog types into.

Written from the route in ``primer/api/routers/access.py``: the prefix
search and the id-naming mode both call the same
``primer/access/service`` functions the system toolset's twin calls.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc

DOCS: dict[str, ToolDoc] = {
    "lookup_users": ToolDoc(
        purpose=(
            "Find users by username prefix, or resolve a list of user ids to "
            "their usernames."
        ),
        when=(
            "Use when you need a person's user id to share with, or the "
            "names behind the ids an entity's sharing lists. Send a prefix "
            "in q, or a comma-separated list in ids (at most 200), or both "
            "left empty for an empty answer. The system toolset's "
            "lookup_users is the same prefix search without the ids "
            "parameter."
        ),
        returns=(
            "A list of `{id, username}` rows, ordered by username for the "
            "prefix search; unknown ids in the ids list are omitted, and "
            "disabled or restricted users are resolved when named by id "
            "(unlike the prefix search, which lists shareable accounts only)."
        ),
        examples=(
            ToolExample(
                args={"q": "mar"},
                returns='[{"id":"user-2","username":"marco.pellegrini"}]',
            ),
        ),
    ),
}
