"""The docs for the ``stt_providers`` toolset: the generated CRUD tools over the speech-to-text provider rows.

Written from the generated CRUD build (``make_crud_router`` in
``primer/api/routers/_crud.py`` mounted from ``primer/api/routers/speech.py``):
the success shape is the route's JSON response body, and the error types are
the problem slugs the dispatch answers (``primer/api/errors.py``) in the
glossary's words. ``q`` is accepted but ignored on the list: these rows
declare no searchable fields. Example args validate against the live
``args_schema`` at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_ROW = (
    '{"id":"stt-provider-a1b2c3","provider":"openai","default_model":"whisper-1",'
    '"config":{"url":"http://asr.local:8006/v1","api_key":"**********"},'
    '"limits":{"max_concurrency":2,"request_timeout_seconds":300.0}}'
)

_PAGE = (
    "a page {kind, offset, length, total, items}: the rows of this page, the "
    "requested offset, how many came back, and the total number of matches; "
    "with a cursor the page is {kind: cursor, next_cursor, items} and "
    "next_cursor is None when the last page has come"
)

DOCS: dict[str, ToolDoc] = {
    "list": ToolDoc(
        purpose="List the speech-to-text provider rows: the configured ASR backends.",
        when=(
            "Use when you need to see which speech-to-text backends are "
            "configured; to narrow the rows with a predicate, use find. "
            "The q parameter is accepted but ignored: these rows have no "
            "searchable fields."
        ),
        returns=(
            f"{_PAGE}. Each row carries "
            "`{id, provider, default_model, config, limits}` with the api key "
            "masked."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "both offset and cursor were supplied, or an order_by "
                    "entry has a direction other than asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="limit is outside 1 to 200 (it defaults to 20), or offset is past the page bound",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the rows",
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 50, "order_by": ["id:asc"]},
                returns='{"kind":"offset","offset":0,"length":1,"total":1,"items":[' + _ROW + "]}",
            ),
            ToolExample(
                args={"offset": 0, "cursor": "stt-page-2"},
                returns="error bad-request: supply either offset or cursor, not both",
            ),
        ),
    ),
    "get": ToolDoc(
        purpose="Read one speech-to-text provider row by its id.",
        when=(
            "Use when you need one configured ASR backend's settings; to "
            "search the rows, use list or find."
        ),
        returns=(
            "the row: {id, provider, default_model, config with the api key "
            "masked, limits}."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no speech-to-text provider row has that id",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(args={"entity_id": "stt-provider-a1b2c3"}, returns=_ROW),
            ToolExample(
                args={"entity_id": "stt-provider-9f3e2d"},
                returns="error not-found: SpeechToTextProvider 'stt-provider-9f3e2d' does not exist",
            ),
        ),
    ),
    "find": ToolDoc(
        purpose="Page the speech-to-text provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the rows by field before paging "
            "them; for an unfiltered page, use list. Admin only."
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
                            "right": {"kind": "value", "value": "openai"},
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
    "create": ToolDoc(
        purpose="Create a speech-to-text provider row: a configured OpenAI-compatible ASR backend.",
        when=(
            "Use when you are adding a new ASR backend to the catalog; to "
            "change an existing row, use update. Admin only."
        ),
        returns=(
            "the created row (201): {id, provider, default_model, config "
            "with the api key masked, limits}."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning="a row with the same id already exists",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a required field is missing (default_model, config.url, "
                    "limits.max_concurrency) or a value is out of range"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the row",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "id": "stt-provider-a1b2c3",
                        "provider": "openai",
                        "default_model": "whisper-1",
                        "config": {"url": "http://asr.local:8006/v1"},
                        "limits": {"max_concurrency": 2},
                    }
                },
                returns=_ROW,
            ),
            ToolExample(
                args={
                    "body": {
                        "id": "stt-provider-a1b2c3",
                        "provider": "openai",
                        "default_model": "whisper-1",
                        "config": {"url": "http://asr.local:8006/v1"},
                    }
                },
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "update": ToolDoc(
        purpose="Replace a speech-to-text provider row in full.",
        when=(
            "Use when you are changing a configured ASR backend; the "
            "replacement is the whole row, not a patch. Admin only."
        ),
        returns=(
            "the replaced row: {id, provider, default_model, config with the "
            "api key masked, limits}."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no speech-to-text provider row has that id",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the body's id differs from the id in the path",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the row's shape",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "stt-provider-a1b2c3",
                    "body": {
                        "id": "stt-provider-a1b2c3",
                        "provider": "openai",
                        "default_model": "whisper-large",
                        "config": {"url": "http://asr.local:8006/v1"},
                        "limits": {"max_concurrency": 2},
                    },
                },
                returns=(
                    '{"id":"stt-provider-a1b2c3","provider":"openai",'
                    '"default_model":"whisper-large","config":{"url":"http://asr.local:8006/v1",'
                    '"api_key":"**********"},"limits":{"max_concurrency":2,"request_timeout_seconds":300.0}}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": 42,
                    "body": {
                        "id": "stt-provider-a1b2c3",
                        "provider": "openai",
                        "default_model": "whisper-1",
                        "config": {"url": "http://asr.local:8006/v1"},
                        "limits": {"max_concurrency": 2},
                    },
                },
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "delete": ToolDoc(
        purpose="Delete a speech-to-text provider row.",
        when=(
            "Use when you are removing an ASR backend you no longer use. "
            "Admin only; it is refused while the active speech config still "
            "names the row."
        ),
        returns="nothing: the row is gone, the answer is an empty result.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no speech-to-text provider row has that id",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the active speech config still references the provider; "
                    "point it elsewhere first"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while deleting the row",
            ),
        ),
        examples=(
            ToolExample(args={"entity_id": "stt-provider-a1b2c3"}, returns="null"),
            ToolExample(
                args={"entity_id": "stt-provider-9f3e2d"},
                returns="error not-found: SpeechToTextProvider 'stt-provider-9f3e2d' does not exist",
            ),
        ),
    ),
}
