"""The docs for the ``workspace_templates`` toolset, written from ``primer/api/routers/_crud.py`` (find) and
``primer/api/routers/access.py`` (get_access and put_access). The other template tools are in the ``workspaces``
toolset.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The sentence a tool that names a template adds to its ``when``: what the caller's
#: access decides (``require`` in primer/access/policy.py).
_ACCESS = (
    " A template you hold no access to answers type=not-found, as an unknown id does; "
    "a level below the one the tool needs answers type=forbidden."
)

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Find WorkspaceTemplate rows by a predicate, across the templates you may read.",
        when=(
            "Use when you have a predicate to run over materialisation recipes (for "
            "example by provider) instead of listing them; not for one template by id "
            "(use ``get_workspace_template``). The answer is scoped to the templates your "
            "person may read: an admin sees every row, everyone else only the readable "
            "ones, and a person who reads none gets an empty page, not an error. Page "
            "with offset or cursor; page size 1 to 200."
        ),
        returns=(
            "a page of WorkspaceTemplate rows: ``{offset, length, total, items}`` in "
            "offset mode, ``{next_cursor, items}`` in cursor mode."
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "page": {"kind": "offset", "offset": 0, "length": 10},
                        "predicate": {
                            "left": {"kind": "field", "name": "provider_id"},
                            "op": "=",
                            "right": {"kind": "value", "value": "k3s-1"},
                        },
                    }
                },
                returns="a page of WorkspaceTemplate rows",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose="Show who a workspace template is shared with, as far as the caller may see it.",
        when=(
            "Use when you need to see a template's sharing (who owns it, who it is "
            "granted to, whether it is public) before you use or edit it; not for "
            "changing the sharing (use ``put_access``) or for the template's recipe (use "
            "``get_workspace_template``)." + _ACCESS
        ),
        returns=(
            "``{owners, grants, public, public_tools, rev, your_level}``: the owners and "
            "grants as user refs, the public flag, and the caller's own level (null after "
            "they gave their own access away)."
        ),
        examples=(
            ToolExample(
                args={"entity_id": "py-base"},
                returns="the sharing view",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Set who a workspace template is shared with (owners only).",
        when=(
            "Use when you change a template's sharing. The body is the whole desired "
            "state: at least one owner, ``read`` or ``full`` grants per user, and "
            "``public``; ``rev``, when given, must match the current sharing or the "
            "answer is a conflict. A new owner or grantee must be an existing, enabled, "
            "non-restricted user (the ones already named may stay); the ones you drop may "
            "have been demoted or deleted. A template has no tools, so ``public_tools`` "
            "is refused. Needs owner access on the template." + _ACCESS
        ),
        returns="the updated sharing view.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is not an object, it names no owner, a grant that is not "
                    "read or full, public tools, or a new owner or grantee who is "
                    "restricted, disabled or missing"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "py-base",
                    "body": {
                        "owners": ["user-1"],
                        "grants": {"user-2": "read"},
                        "public": False,
                        "rev": 2,
                    },
                },
                returns="the updated sharing view",
            ),
        ),
    ),
}
