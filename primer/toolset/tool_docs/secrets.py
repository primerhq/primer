"""The docs for the generated ``secrets`` route toolset (task 1.3).

The four generated operations of the ``/v1/secrets`` surface: ``find``,
``get`` (the row reads; the value is write-only, so they serve the mask and
the fingerprint) and the access sub-resource (``get_access``,
``put_access``). The list/create/update/delete verbs are curated by the
``system`` toolset (``system__list_secrets`` and its siblings); each doc is
written from the route handler (``primer/api/routers/secrets.py`` over
``make_crud_router`` and ``make_access_router``, the access service in
``primer/access/service.py``): the returns and the error types are what the
handler really answers, and the example args validate against the tool's
args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose=(
            "Find the secret rows matching a predicate, paged; every row "
            "serves the mask and fingerprint, never the value."
        ),
        when=(
            "Use when filtering secrets by field values (a predicate or "
            "``order_by`` on the ``value`` field is refused); for an "
            "unfiltered page use ``system__list_secrets``, for one known id "
            "``secrets__get``."
        ),
        returns=(
            "`{kind, items, length, total}` for an offset page (or "
            "`{kind, items, length, next_cursor}` for a cursor one): a page "
            "of secret rows, each ``value`` the mask ``\"***\"`` beside its "
            "``fingerprint``."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="the cursor does not belong to this request, or the predicate cannot be translated",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is malformed (a missing or mis-kinded ``page``), or the predicate or ``order_by`` names a secret field",
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the store backend failed to run the query (the 502 the route answers for a storage fault)",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal fault with no more specific type (the 500 catch-all)",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "name"},
                            "op": "=",
                            "right": {"kind": "value", "value": "deploy_key"},
                        },
                    }
                },
                returns=(
                    '{"kind":"offset","items":[{"id":"secret-1","name":"deploy_key",'
                    '"value":"***","fingerprint":"9f86d081"}],"length":1,"total":1}'
                ),
            ),
            ToolExample(
                args={"body": {"predicate": None}},
                returns="error validation-error: page is required",
            ),
        ),
    ),
    "get": ToolDoc(
        purpose="Read one secret row by its id, with the value masked.",
        when=(
            "Use when you know the exact id and need the row's name, "
            "fingerprint or timestamps; the value is never returned, so use "
            "a `${secret:NAME}` placeholder to employ it. For a predicate "
            "use ``secrets__find``."
        ),
        returns=(
            "the row: ``id``, ``name``, ``description``, ``value`` as the "
            "mask ``\"***\"``, ``fingerprint``, ``last_used_at``, "
            "``created_at``, ``updated_at`` and the row's ``access``."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such secret exists, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the store backend failed to read the row (the 502 the route answers for a storage fault)",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal fault with no more specific type (the 500 catch-all)",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "secret-1"},
                returns=(
                    '{"id":"secret-1","name":"deploy_key","value":"***",'
                    '"fingerprint":"9f86d081","last_used_at":null}'
                ),
            ),
            ToolExample(
                args={"entity_id": "secret-9"},
                returns="error not-found: Secret 'secret-9' does not exist",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose=(
            "Read the sharing of a secret row: its owners, its grants and "
            "its public flag."
        ),
        when=(
            "Use when you need to see who may use or manage a secret before "
            "changing it; the ``rev`` it answers is the one "
            "``secrets__put_access`` guards on. For the row itself use "
            "``secrets__get``."
        ),
        returns=(
            "`{owners, grants, public, public_tools, rev, your_level}`: the "
            "owner and grantee user references (``id`` and ``username``), "
            "the public flag, and the caller's own level (absent once the "
            "caller has given theirs away)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such secret exists, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the store backend failed to read the row or the user references (the 502 the route answers for a storage fault)",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal fault with no more specific type (the 500 catch-all)",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "secret-1"},
                returns=(
                    '{"owners":[{"id":"u-1","username":"sam"}],'
                    '"grants":[{"user":{"id":"u-2","username":"lee"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":3,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "secret-9"},
                returns="error not-found: Secret 'secret-9' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose=(
            "Replace the sharing of a secret row in full: its owners, its "
            "per-user grants and its public flag."
        ),
        when=(
            "Use when changing who may use or manage a secret; the body is "
            "the whole desired state, guarded by the current ``rev``. To "
            "read the sharing (and its ``rev``) first use "
            "``secrets__get_access``."
        ),
        returns=(
            "the new sharing in the read's ``{owners, grants, public, "
            "public_tools, rev, your_level}`` shape, with ``rev`` bumped by "
            "one."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such secret exists, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds less than owner on the row",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the ``rev`` sent is not the current one, or a writer moved the sharing meanwhile",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body leaves the row without an owner, names a new "
                    "owner or grantee that is a missing, disabled or "
                    "restricted user, or sets ``public_tools`` (a secret has "
                    "no tools to make public)"
                ),
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the store backend failed to write the access block (the 502 the route answers for a storage fault)",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal fault with no more specific type (the 500 catch-all)",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "secret-1",
                    "body": {
                        "owners": ["u-1"],
                        "grants": {"u-2": "read"},
                        "public": False,
                        "rev": 3,
                    },
                },
                returns=(
                    '{"owners":[{"id":"u-1","username":"sam"}],'
                    '"grants":[{"user":{"id":"u-2","username":"lee"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":4,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "secret-1",
                    "body": {"owners": ["u-1"], "grants": {}, "public": False, "rev": 1},
                },
                returns="error conflict: the sharing of Secret 'secret-1' changed since rev 1; reload it",
            ),
        ),
    ),
}
