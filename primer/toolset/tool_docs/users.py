"""Docs for the ``users`` toolset: the user lookup the share dialog types into.

Written from the route in ``primer/api/routers/access.py``: the prefix
search and the id-naming mode both call the same
``primer/access/service`` functions the system toolset's twin calls.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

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
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not a full account; restricted users cannot look up users",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="more than 200 ids in one ids list, or limit outside 1 to 20",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the user rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"q": "mar"},
                returns='[{"id":"user-2","username":"marco.pellegrini"}]',
            ),
            ToolExample(
                args={"ids": "user-1,user-2"},
                returns=(
                    '[{"id":"user-1","username":"sara.okafor"},'
                    '{"id":"user-2","username":"marco.pellegrini"}]'
                ),
            ),
            ToolExample(
                args={"q": "mar", "limit": 100},
                returns="error validation-error: limit: Input should be less than or equal to 20",
            ),
        ),
    ),
}
