"""The docs for the ``artifact_storage_providers`` toolset: the generated find, the type metadata, the active-store selection, and the draft/saved round-trip probes.

Written from ``primer/api/routers/artifact_storage.py`` and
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
    '{"id":"artifact-storage-provider-6b7c8d","provider":"filesystem",'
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
        purpose="Page the artifact-storage provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the provider rows by field before "
            "paging them; for an unfiltered page, use the system toolset's "
            "list_artifact_storage_providers. Admin only."
        ),
        returns=_PAGE,
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing its page, or the page's length is "
                    "outside 1 to 200"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the rows",
            ),
        ),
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
            ToolExample(
                args={"body": {"page": {"kind": "offset", "offset": 0, "length": 500}}},
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "list_artifact_storage_types": ToolDoc(
        purpose="List the provider-type metadata for the artifact-storage form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new artifact store and need the "
            "field shape to fill in for each kind (db, filesystem, s3); to "
            "check a half-filled store, use "
            "test_artifact_storage_draft."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable}, each config field with its key, label, type, "
            "required flag and help text."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while building the metadata",
            ),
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
            ToolExample(
                args={},
                returns="error backend-error: An unexpected error occurred. The incident has been logged.",
            ),
        ),
    ),
    "put_active_artifact_storage_config": ToolDoc(
        purpose="Select the artifact-storage provider that new artifacts are written to, probing the store first.",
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
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the selection",
            ),
        ),
        examples=(
            ToolExample(
                args={"body": {"provider_id": "artifact-storage-provider-6b7c8d"}},
                returns=(
                    '{"id":"_active_artifact_storage_config",'
                    '"provider_id":"artifact-storage-provider-6b7c8d"}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "test_artifact_storage_draft": ToolDoc(
        purpose="Test a draft artifact-storage provider with a live round trip before it is saved, preparing a new filesystem root the way a save would.",
        when=(
            "Use when you want to verify a half-filled artifact store "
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
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probe",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing or is not an object",
            ),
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
            ToolExample(
                args={
                    "body": {
                        "provider": "s3",
                        "config": {
                            "bucket": "primer-artifacts",
                            "endpoint_url": "https://s3.example.com",
                            "region": "eu-west-1",
                            "access_key": "AKIA-4f3e2d1c0b9a",
                            "secret_key": "9f8e7d6c5b4a3z2y1x0w",
                        },
                    }
                },
                returns=(
                    '{"ok":false,"step":"put","error":"ClientError: An '
                    'error occurred (AccessDenied) when calling the '
                    'PutObject operation: Access Denied"}'
                ),
            ),
            ToolExample(
                args={
                    "body": {"provider": "db"},
                },
                returns="error backend-error: An unexpected error occurred. The incident has been logged.",
            ),
        ),
    ),
    "test_saved_artifact_storage_provider": ToolDoc(
        purpose="Test a saved artifact-storage provider with a live round trip, using its stored, unmasked config.",
        when=(
            "Use when you want to verify a provider that is already saved; "
            "the stored secrets never travel over the wire to this call. "
            "For a form that is not saved yet, use "
            "test_artifact_storage_draft. Admin only."
        ),
        returns=(
            "{ok: true} when the round trip succeeds; a failure answers "
            "{ok: false, step, error}, naming the step that failed."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no artifact-storage provider with that id",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probe",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "artifact-storage-provider-6b7c8d"},
                returns='{"ok":true}',
            ),
            ToolExample(
                args={"provider_id": "artifact-storage-0f9e8d"},
                returns="error not-found: ArtifactStorageProvider 'artifact-storage-0f9e8d' does not exist",
            ),
        ),
    ),
}
