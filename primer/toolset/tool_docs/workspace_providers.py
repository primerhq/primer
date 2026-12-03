"""The docs for the ``workspace_providers`` toolset: the generated REST tools over the
workspace backend rows (batch 1).

Every doc is written from the router factory in ``primer/api/routers/_crud.py`` (find and
update) and the access sub-resource in ``primer/api/routers/access.py`` plus
``primer/access/service.py`` (get_access and put_access), over the provider pre-hooks in
``primer/api/routers/workspaces.py`` and the exception handlers in ``primer/api/errors.py``
(400 bad-request, 403 forbidden, 404 not-found, 409 conflict, 422 validation-error, 500
storage-error). The find and update routes are admin-only (the provider row carries its
connection); the access sub-resource is on the user tier, and its service lets only
admins change the use grants. Example args validate against the live args_schema at
catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Find WorkspaceProvider rows by a predicate.",
        when=(
            "Use when you have a predicate to run over the configured workspace backends "
            "(for example by kind) instead of listing every one; not for the non-admin "
            "view of the providers you may use (use ``list_workspace_provider_choices``) "
            "or for one provider by id (use ``get_workspace_provider``). Admins only. "
            "Page with offset or cursor; page size 1 to 200."
        ),
        returns=(
            "a page of WorkspaceProvider rows: ``{offset, length, total, items}`` in "
            "offset mode, ``{next_cursor, items}`` in cursor mode; each row carries its "
            "``provider`` discriminator and its discriminated ``config``."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad page, a predicate or order_by the schema refuses, or a field "
                    "that holds a secret (a connection credential) in either"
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
                            "left": {"kind": "field", "name": "provider"},
                            "op": "=",
                            "right": {"kind": "value", "value": "kubernetes"},
                        },
                    }
                },
                returns="a page of the Kubernetes providers",
            ),
            ToolExample(
                args={"body": {"page": {"kind": "cursor"}}},
                returns="error validation-error: body.page: field required (length)",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose="Show who may use a workspace provider: its sharing, as far as the caller may see it.",
        when=(
            "Use when you need to see a provider's sharing before you use it. A "
            "non-admin sees only their own level and whether the provider is public: "
            "never the owners or the other grants, so a colleague's use grant cannot be "
            "enumerated; an admin sees everything. Not for changing the sharing (use "
            "``put_access``) or for the provider's own configuration (use "
            "``get_workspace_provider``)."
        ),
        returns=(
            "``{owners, grants, public, public_tools, rev, your_level}``; for a "
            "non-admin on a use-grant resource, ``owners`` and ``grants`` are empty, "
            "``public_tools`` is empty and ``rev`` is 0."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such provider, or you hold no level on it"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the provider"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the row"),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "k3s-1"},
                returns="the sharing view (a non-admin sees your_level and public only)",
            ),
            ToolExample(
                args={"entity_id": "nope"},
                returns="error not-found: WorkspaceProvider 'nope' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Set the use grants on a workspace provider (admins only in effect).",
        when=(
            "Use when an admin shares a provider for use. The use-grant shape: no "
            "owners, only ``read`` grants (meaning use), no public tools; ``rev``, when "
            "given, must match the current sharing or the answer is a conflict. A "
            "grantee may read the access view; anyone else answers not found. Only admins "
            "can actually change it: admins hold owner by role, so a non-admin's edit is "
            "a forbidden."
        ),
        returns="the updated sharing view.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is not an object, or it names owners, a grant that is not "
                    "read, or public tools (a use-grant resource has none)"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(type="not-found", meaning="no such provider, or the caller holds no level on it"),
            ToolErrorDoc(type="conflict", meaning="``rev`` is stale, or the sharing changed under the call"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "k3s-1",
                    "body": {"owners": [], "grants": {"user-1": "read"}, "public": False, "rev": 3},
                },
                returns="the updated sharing view",
            ),
            ToolExample(
                args={
                    "entity_id": "k3s-1",
                    "body": {"owners": [], "grants": {"user-1": "write"}},
                },
                returns="error validation-error: body.grants: input is not a valid level (use grants are read only)",
            ),
        ),
    ),
    "update": ToolDoc(
        purpose="Replace a WorkspaceProvider row in full: the body is the new row.",
        when=(
            "Use when an admin edits a configured backend; the row's use grant is kept as "
            "stored and is never taken from the body. Not for creating (use "
            "``create_workspace_provider``) or retiring one (use "
            "``delete_workspace_provider``): a provider a template or a workspace still "
            "references refuses deletion, and a reserved id (a built-in provider) is "
            "refused for update. A secret served masked is kept when you send the body "
            "you read back; a mask that cannot be restored is a validation error. Admins "
            "only."
        ),
        returns="the updated provider row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is not a valid WorkspaceProvider, a text field over its "
                    "cap, or a served mask that cannot be restored"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="the id is reserved (a built-in provider)"),
            ToolErrorDoc(type="conflict", meaning="the path id and the body id differ, or the row's sharing changed under the call"),
            ToolErrorDoc(type="not-found", meaning="no such provider"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "local-1",
                    "body": {
                        "id": "local-1",
                        "provider": "local",
                        "config": {"kind": "local", "root_path": "/srv/primer-workspaces"},
                    },
                },
                returns="the updated provider row",
            ),
            ToolExample(
                args={
                    "entity_id": "nope",
                    "body": {"id": "nope", "provider": "local", "config": {"kind": "local"}},
                },
                returns="error not-found: WorkspaceProvider 'nope' does not exist",
            ),
        ),
    ),
}
