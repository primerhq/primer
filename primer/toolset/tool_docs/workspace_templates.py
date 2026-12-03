"""The docs for the ``workspace_templates`` toolset: the generated REST tools over the
workspace template rows (batch 1).

Every doc is written from the router factory in ``primer/api/routers/_crud.py`` (find),
the access sub-resource in ``primer/api/routers/access.py`` plus ``primer/access/service.py``
(get_access and put_access), the template pre-hooks in ``primer/api/routers/workspaces.py``
and the exception handlers in ``primer/api/errors.py`` (403 forbidden, 404 not-found, 409
conflict, 422 validation-error, 500 storage-error). The router is user-tier and owned: the
rows carry their sharing, list and find are scoped to the caller's readable set, a
readable set of none answers an empty page, and the update/delete verbs the batch does not
document are curated (the ``workspaces__*`` template tools). Example args validate against
the live args_schema at catalogue build.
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
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad page, a predicate or order_by the schema refuses, or a field "
                    "that holds a secret (a file-source password) in either"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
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
            ToolExample(
                args={"body": {"page": {"kind": "cursor"}}},
                returns="error validation-error: body.page: field required (length)",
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
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such template, or you hold no level on it"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the template"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the row"),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "py-base"},
                returns="the sharing view",
            ),
            ToolExample(
                args={"entity_id": "nope"},
                returns="error not-found: WorkspaceTemplate 'nope' does not exist",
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
            ToolErrorDoc(type="forbidden", meaning="you hold below owner access on the template"),
            ToolErrorDoc(type="not-found", meaning="no such template, or you hold no level on it"),
            ToolErrorDoc(type="conflict", meaning="``rev`` is stale, or the sharing changed under the call"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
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
            ToolExample(
                args={
                    "entity_id": "py-base",
                    "body": {"owners": ["user-1"], "grants": {"user-2": "write"}},
                },
                returns="error validation-error: body.grants: input is not a valid level",
            ),
        ),
    ),
}
