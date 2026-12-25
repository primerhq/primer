"""The docs for the ``tts_providers`` toolset: the generated CRUD tools over the text-to-speech provider rows.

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
    '{"id":"tts-provider-c4d5e6","provider":"openai","default_model":"kokoro",'
    '"default_voice":"af_heart","config":{"url":"http://tts.local:8004/v1",'
    '"api_key":"**********"},"limits":{"max_concurrency":2,"request_timeout_seconds":300.0}}'
)

_PAGE = (
    "a page {kind, offset, length, total, items}: the rows of this page, the "
    "requested offset, how many came back, and the total number of matches; "
    "with a cursor the page is {kind: cursor, next_cursor, items} and "
    "next_cursor is None when the last page has come"
)

DOCS: dict[str, ToolDoc] = {
    "list": ToolDoc(
        purpose="List the text-to-speech provider rows: the configured TTS backends.",
        when=(
            "Use when you need to see which text-to-speech backends are "
            "configured; to narrow the rows with a predicate, use find. "
            "The q parameter is accepted but ignored: these rows have no "
            "searchable fields."
        ),
        returns=(
            f"{_PAGE}. Each row carries "
            "`{id, provider, default_model, default_voice, config, limits}` "
            "with the api key masked."
        ),
        examples=(
            ToolExample(
                args={"limit": 50, "order_by": ["id:asc"]},
                returns='{"kind":"offset","offset":0,"length":1,"total":1,"items":[' + _ROW + "]}",
            ),
        ),
    ),
    "get": ToolDoc(
        purpose="Read one text-to-speech provider row by its id.",
        when=(
            "Use when you need one configured TTS backend's settings; to "
            "search the rows, use list or find."
        ),
        returns=(
            "the row: {id, provider, default_model, default_voice, config "
            "with the api key masked, limits}."
        ),
        examples=(
            ToolExample(args={"entity_id": "tts-provider-c4d5e6"}, returns=_ROW),
        ),
    ),
    "find": ToolDoc(
        purpose="Page the text-to-speech provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the rows by field before paging "
            "them; for an unfiltered page, use list. Admin only."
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
                            "right": {"kind": "value", "value": "openai"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 50},
                    }
                },
                returns='{"kind":"offset","offset":0,"length":1,"total":1,"items":[' + _ROW + "]}",
            ),
        ),
    ),
    "create": ToolDoc(
        purpose="Create a text-to-speech provider row: a configured OpenAI-compatible TTS backend.",
        when=(
            "Use when you are adding a new TTS backend to the catalog; to "
            "change an existing row, use update. Admin only."
        ),
        returns=(
            "the created row (201): {id, provider, default_model, "
            "default_voice, config with the api key masked, limits}."
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "id": "tts-provider-c4d5e6",
                        "provider": "openai",
                        "default_model": "kokoro",
                        "default_voice": "af_heart",
                        "config": {"url": "http://tts.local:8004/v1"},
                        "limits": {"max_concurrency": 2},
                    }
                },
                returns=_ROW,
            ),
        ),
    ),
    "update": ToolDoc(
        purpose="Replace a text-to-speech provider row in full.",
        when=(
            "Use when you are changing a configured TTS backend; the "
            "replacement is the whole row, not a patch. Admin only."
        ),
        returns=(
            "the replaced row: {id, provider, default_model, default_voice, "
            "config with the api key masked, limits}."
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "tts-provider-c4d5e6",
                    "body": {
                        "id": "tts-provider-c4d5e6",
                        "provider": "openai",
                        "default_model": "kokoro",
                        "default_voice": "af_bella",
                        "config": {"url": "http://tts.local:8004/v1"},
                        "limits": {"max_concurrency": 2},
                    },
                },
                returns=(
                    '{"id":"tts-provider-c4d5e6","provider":"openai",'
                    '"default_model":"kokoro","default_voice":"af_bella",'
                    '"config":{"url":"http://tts.local:8004/v1","api_key":"**********"},'
                    '"limits":{"max_concurrency":2,"request_timeout_seconds":300.0}}'
                ),
            ),
        ),
    ),
    "delete": ToolDoc(
        purpose="Delete a text-to-speech provider row.",
        when=(
            "Use when you are removing a TTS backend you no longer use. "
            "Admin only; it is refused while the active speech config still "
            "names the row."
        ),
        returns="nothing: the row is gone, the answer is an empty result.",
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the active speech config still references the provider; "
                    "point it elsewhere first"
                ),
            ),
        ),
        examples=(
            ToolExample(args={"entity_id": "tts-provider-c4d5e6"}, returns="null"),
        ),
    ),
}
