"""The docs for the ``object_store_providers`` toolset: the generated find, the type metadata, the active-store selection, the store health list, and the draft/saved round-trip probes.

Written from ``primer/api/routers/object_store.py`` and
``primer/api/routers/_crud.py`` for the generated find. Only the types
metadata reads at the user tier; the probes, the find and the
active-config write stay admin. The error types are the problem slugs the
dispatch answers (``primer/api/errors.py``) in the glossary's words.
Example args validate against the live ``args_schema`` at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_ROW = (
    '{"id":"object-store-provider-6b7c8d","provider":"filesystem",'
    '"config":{"root":"/var/lib/primer/artifacts"}}'
)

_PAGE = (
    "a page {kind, offset, length, total, items}: the rows of this page, the "
    "requested offset, how many came back, and the total number of matches; "
    "with a cursor the page is {kind: cursor, next_cursor, items} and "
    "next_cursor is None when the last page has come"
)

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Page the object-store provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the provider rows by field before "
            "paging them; for an unfiltered page, use the system toolset's "
            "list_object_store_providers. Admin only."
        ),
        returns=_PAGE,
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "provider"},
                            "op": "=",
                            "right": {"kind": "value", "value": "filesystem"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 50},
                    }
                },
                returns='{"kind":"offset","offset":0,"length":1,"total":1,"items":[' + _ROW + "]}",
            ),
        ),
    ),
    "list_object_store_problems": ToolDoc(
        purpose="List the machines that have a problem with a filesystem object store, with what is wrong on each.",
        when=(
            "Use when you are about to move files to an object store, or a "
            "store an upload goes to is failing; to test one store yourself, "
            "use test_object_store_draft. Admin only."
        ),
        returns=(
            "one entry per machine and problem: {store_id, host, problem, "
            "detail, checked_at}. problem is unusable (the store cannot be "
            "used on that host), started_empty (a folder store found its "
            "folder gone and started an empty one), or not_on_a_volume (its "
            "folder is on the container's own disk); detail says what to "
            "change. An empty list means no server found a problem with a "
            "filesystem store; database and S3 stores are not checked here, "
            "use test_saved_object_store_provider for those."
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '[{"store_id":"object-store-local","host":"api-pod-1",'
                    '"problem":"not_on_a_volume","detail":"its folder is on '
                    'the container\'s own disk, so its files are lost when '
                    'the container is replaced; mount a volume there",'
                    '"checked_at":"2026-12-29T09:00:00Z"}]'
                ),
            ),
        ),
    ),
    "list_object_store_types": ToolDoc(
        purpose="List the provider-type metadata for the object-store form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new object store and need the "
            "field shape to fill in for each kind (db, filesystem, s3); to "
            "check a half-filled store, use "
            "test_object_store_draft."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable}, each config field with its key, label, type, "
            "required flag and help text."
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"db":{"label":"Database (in primer\'s own database)",'
                    '"config_fields":[],"row_fields":[],"discoverable":false},'
                    '"filesystem":{"label":"Filesystem (a folder shared by '
                    'every server pod)","config_fields":[{"key":"root",'
                    '"label":"Root directory","type":"text","required":true}],'
                    '"row_fields":[],"discoverable":false}}'
                ),
            ),
        ),
    ),
    "put_active_object_store_config": ToolDoc(
        purpose="Select the object-store provider that new artifacts are written to, probing the store first.",
        when=(
            "Use when you are switching new writes to a different store "
            "(the database, a shared filesystem root, or S3); artifacts "
            "already written stay where they were written. Admin only."
        ),
        returns=(
            "the active-config row: {id, provider_id}, the provider new "
            "artifacts go to, now the selected one; the answer only comes "
            "back when the probe of the store succeeded."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "provider_id is missing, names no saved provider, or "
                    "the probe of the store failed"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the store was deleted, or another selection landed, "
                    "while the probe was running; retry with the current "
                    "selection"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"body": {"provider_id": "object-store-provider-6b7c8d"}},
                returns=(
                    '{"id":"_active_object_store_config",'
                    '"provider_id":"object-store-provider-6b7c8d"}'
                ),
            ),
        ),
    ),
    "test_object_store_draft": ToolDoc(
        purpose="Test a draft object-store provider with a live round trip before it is saved, preparing a new filesystem root the way a save would.",
        when=(
            "Use when you want to verify a half-filled object store "
            "before creating the row; a draft that names a saved row's id "
            "re-uses that row's stored secrets for the fields you left "
            "masked. Admin only."
        ),
        returns=(
            "{ok: true} when the round trip (a put, a read-back and a "
            "delete of a temp object) succeeds, leaving no bytes behind; a "
            "failure answers {ok: false, step, error}, naming the step that "
            "failed (prepare, build, initialize, put, get or delete). A "
            "draft that cannot be a row answers {ok: false, error: "
            "\"invalid draft: ...\"}."
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "provider": "filesystem",
                        "config": {"root": "/var/lib/primer/artifacts"},
                    }
                },
                returns='{"ok":true}',
            ),
        ),
    ),
    "test_saved_object_store_provider": ToolDoc(
        purpose="Test a saved object-store provider with a live round trip, using its stored, unmasked config.",
        when=(
            "Use when you want to verify a provider that is already saved; "
            "the stored secrets never travel over the wire to this call. "
            "For a form that is not saved yet, use "
            "test_object_store_draft. Admin only."
        ),
        returns=(
            "{ok: true} when the round trip succeeds; a failure answers "
            "{ok: false, step, error}, naming the step that failed."
        ),
        examples=(
            ToolExample(
                args={"provider_id": "object-store-provider-6b7c8d"},
                returns='{"ok":true}',
            ),
        ),
    ),
}
