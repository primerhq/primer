"""The docs for the ``workspace_access`` toolset: the generated REST tools over a
workspace's sharing (batch 1).

Every doc is written from the access sub-resource in ``primer/api/routers/access.py`` plus
``primer/access/service.py`` (get_access_view and set_access) and the exception handlers in
``primer/api/errors.py`` (403 forbidden, 404 not-found, 409 conflict, 422 validation-error,
500 storage-error). The sub-resource is on the user tier: a workspace the caller's person
holds no level on answers not found, a level below the one the verb needs answers
forbidden, and a put writes the ``access`` block alone, guarded on its ``rev``. Example
args validate against the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The sentence a tool that names a workspace adds to its ``when``: what the caller's
#: access decides (``require`` in primer/access/policy.py).
_ACCESS = (
    " A workspace you hold no access to answers type=not-found, as an unknown id does; "
    "a level below the one the tool needs answers type=forbidden."
)

DOCS: dict[str, ToolDoc] = {
    "get_access": ToolDoc(
        purpose="Show who a workspace is shared with, as far as the caller may see it.",
        when=(
            "Use when you need to see a workspace's sharing (owners, grants, public) to "
            "know who can reach it; not for changing the sharing (use ``put_access``) or "
            "for the workspace row itself (use ``get_workspace``)." + _ACCESS
        ),
        returns=(
            "``{owners, grants, public, public_tools, rev, your_level}``: the owners and "
            "grants as user refs, the public flag, and the caller's own level (null after "
            "they gave their own access away)."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such workspace, or you hold no level on it"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the row"),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "ws-1"},
                returns="the sharing view",
            ),
            ToolExample(
                args={"entity_id": "nope"},
                returns="error not-found: Workspace 'nope' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Set who a workspace is shared with (owners only).",
        when=(
            "Use when you change a workspace's sharing. The body is the whole desired "
            "state: at least one owner, ``read`` or ``full`` grants per user, and "
            "``public``; ``rev``, when given, must match the current sharing or the "
            "answer is a conflict. A new owner or grantee must be an existing, enabled, "
            "non-restricted user (the ones already named may stay); the ones you drop may "
            "have been demoted or deleted. A workspace has no tools, so ``public_tools`` "
            "is refused. The write touches the sharing alone: the row's contents and "
            "phase are never written by it. Needs owner access on the workspace." + _ACCESS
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
            ToolErrorDoc(type="forbidden", meaning="you hold below owner access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or you hold no level on it"),
            ToolErrorDoc(type="conflict", meaning="``rev`` is stale, or the sharing changed under the call"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "ws-1",
                    "body": {
                        "owners": ["user-1"],
                        "grants": {"user-2": "full"},
                        "public": False,
                        "rev": 1,
                    },
                },
                returns="the updated sharing view",
            ),
            ToolExample(
                args={
                    "entity_id": "ws-1",
                    "body": {"owners": ["user-1"], "grants": {"user-2": "write"}},
                },
                returns="error validation-error: body.grants: input is not a valid level",
            ),
        ),
    ),
}
