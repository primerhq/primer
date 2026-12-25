"""Docs for the ``system`` toolset's access area: the entity-access tools
and the user lookup.

The area modules of the ``system`` package are merged into the registry's
``DOCS`` by ``tool_docs/system/__init__.py`` (a bare id in two area modules
fails the build). Written from the handlers in
``primer/toolset/_system_access.py``: they call the same
``primer/access/service`` functions the REST routes call, so the rules
(read access to read, owners to write, the rev guard, full enabled users
only) are what the service really enforces.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_entity_access": ToolDoc(
        purpose=(
            "Read who an entity is shared with: its owners, the per-user "
            "grants, whether it is public, and your own level on it."
        ),
        when=(
            "Use when checking an agent, graph, toolset, workspace template, "
            "channel, collection, trigger, workspace, model profile "
            "or provider's sharing before changing it. Needs read access; an "
            "entity you cannot read answers not-found. Changing the sharing "
            "is system__set_entity_access."
        ),
        returns=(
            "`{owners, grants, public, public_tools, rev, your_level}`: "
            "owners and grant users are `{id, username}`; each grant carries "
            "its level (read or full); your_level is read, full or owner, or "
            "null when you hold no access. A non-admin reading grantable "
            "infrastructure (a model profile or provider) gets the masked "
            "view: owners, grants and public_tools empty and rev 0, only "
            "public and your_level filled, so it reads like nothing is "
            "shared."
        ),
        examples=(
            ToolExample(
                args={"kind": "agent", "id": "primer"},
                returns=(
                    '{"owners":[{"id":"user-1","username":"sara.okafor"}],'
                    '"grants":[{"user":{"id":"user-2","username":"marco.pellegrini"},'
                    '"level":"read"}],"public":false,"public_tools":[],"rev":3,'
                    '"your_level":"full"}'
                ),
            ),
        ),
    ),
    "set_entity_access": ToolDoc(
        purpose=(
            "Set who an entity is shared with: the owners, the per-user "
            "grants, the public flag, and the per-tool public list on a "
            "toolset. The whole desired state is sent; the rev you last read "
            "guards against a stale editor."
        ),
        when=(
            "Use when sharing an entity with other users, making it public, "
            "or handing ownership to someone else. Owners only; a stale rev "
            "answers conflict. For a model profile or provider the shape is "
            "use-only: owners stays empty, every grant is read, and only "
            "admins change it."
        ),
        returns=(
            "The new sharing, as get_entity_access returns it, with the rev "
            "bumped."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the kind is unknown, a grant names a disabled or "
                    "non-full user, or public_tools is sent to a kind without "
                    "per-tool flags"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "kind": "agent",
                    "id": "primer",
                    "owners": ["user-1"],
                    "grants": {"user-2": "read"},
                    "public": False,
                    "rev": 3,
                },
                returns=(
                    '{"owners":[{"id":"user-1","username":"sara.okafor"}],'
                    '"grants":[{"user":{"id":"user-2","username":"marco.pellegrini"},'
                    '"level":"read"}],"public":false,"public_tools":[],"rev":4,'
                    '"your_level":"owner"}'
                ),
            ),
        ),
    ),
    "lookup_users": ToolDoc(
        purpose=(
            "Find users to share with by username prefix: their id and "
            "username."
        ),
        when=(
            "Use when you know part of a person's username and need their "
            "user id for system__set_entity_access. It answers enabled full "
            "users only; restricted and disabled accounts are not shareable, "
            "so they are not listed."
        ),
        returns=(
            "A list of `{id, username}` rows, ordered by username, at most "
            "limit (default 10, up to 20)."
        ),
        examples=(
            ToolExample(
                args={"q": "ali", "limit": 5},
                returns=(
                    '[{"id":"user-1","username":"alice.wong"},'
                    '{"id":"user-7","username":"alicia.ross"}]'
                ),
            ),
        ),
    ),
}
