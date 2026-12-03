"""The docs for the ``providers`` toolset: the provider-type metadata and the draft tests shared by the model-family provider forms.

Written from ``primer/api/routers/providers.py``: the three ``_types``
routes answer static form metadata (one entry per provider type), and the
two ``_test`` routes answer a draft nobody has saved -- always HTTP 200,
``{ok: true, ...}`` or ``{ok: false, ...}`` in the body, nothing stored.
The only error the dispatch answers besides that is an internal failure,
so the docs carry ``backend-error``. Example args validate against the
live ``args_schema`` at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_INTERNAL_500 = (
    "error backend-error: An unexpected error occurred. "
    "The incident has been logged."
)

DOCS: dict[str, ToolDoc] = {
    "list_llm_provider_types": ToolDoc(
        purpose="List the provider-type metadata for the LLM provider form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new LLM provider and need the "
            "field shape to fill in for each kind (openresponses, openchat, "
            "gemini, anthropic, ollama, openrouter, claude_code, codex, "
            "antigravity); to probe a half-filled config, use the "
            "discover_llm_models tool of the llm_providers toolset. Admin "
            "only."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable, limits}, each config field with its key, label, "
            "type, required flag, options and help text; limits flags that "
            "every row carries a limits block."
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
                    '{"ollama":{"label":"Ollama","config_fields":[{"key":"url",'
                    '"label":"Base URL","type":"url","required":true},'
                    '{"key":"api_key","label":"API key (optional)",'
                    '"type":"password","required":false}],"row_fields":[],'
                    '"discoverable":true,"limits":true},'
                    '"anthropic":{"label":"Anthropic","config_fields":[{'
                    '"key":"api_key","label":"API key (optional)",'
                    '"type":"password","required":false}],"row_fields":[],'
                    '"discoverable":true,"limits":true}}'
                ),
            ),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
    "list_embedding_provider_types": ToolDoc(
        purpose="List the provider-type metadata for the embedding provider form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new embedding provider and need "
            "the field shape to fill in for each kind (openai, huggingface, "
            "gemini); to probe a half-filled config, use "
            "draft_test_embedding_provider. Admin only."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable, limits}, each config field with its key, label, "
            "type, required flag and help text; limits flags that every row "
            "carries a limits block."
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
                    '{"huggingface":{"label":"HuggingFace (local '
                    'sentence-transformers)","config_fields":[{"key":"token",'
                    '"label":"API token (optional)","type":"password",'
                    '"required":false}],"row_fields":[{"key":"models",'
                    '"label":"Models","type":"model_list","required":true}],'
                    '"discoverable":false,"limits":true}}'
                ),
            ),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
    "list_cross_encoder_provider_types": ToolDoc(
        purpose="List the provider-type metadata for the cross-encoder provider form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new cross-encoder provider and "
            "need the field shape to fill in (huggingface is the only kind); "
            "to probe a half-filled config, use "
            "draft_test_cross_encoder_provider. Admin only."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable, limits}, each config field with its key, label, "
            "type, required flag and help text; limits flags that every row "
            "carries a limits block."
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
                    '{"huggingface":{"label":"HuggingFace (local '
                    'sentence-transformers)","config_fields":[{"key":"token",'
                    '"label":"HF token (optional for public repos)",'
                    '"type":"password","required":false}],'
                    '"row_fields":[{"key":"models","label":"Models",'
                    '"type":"model_list","required":true}],'
                    '"discoverable":false,"limits":true}}'
                ),
            ),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
    "draft_test_embedding_provider": ToolDoc(
        purpose="Test a draft embedding provider before it is saved: list the models an openai or gemini server offers, or check each named Hugging Face model on the Hub.",
        when=(
            "Use when you want to verify a half-filled embedding provider "
            "form before creating the row; it stores nothing, so a draft "
            "can be tested as often as it is edited. "
            "discover_embedding_models probes the same draft against the "
            "upstream's own list, but answers bad-request on any failure "
            "and has no Hub check for huggingface names. Admin only."
        ),
        returns=(
            "openai and gemini: {ok, models}, the model names the server "
            "lists. huggingface: {ok, models, checks}, one {name, ok, "
            "status} verdict per model the draft names, plus an error naming "
            "the failed ones when any fail. A draft that cannot be a row "
            "answers {ok: false, error: \"invalid draft: ...\"}."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probe (an upstream the probe calls cannot even be asked)",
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
                        "provider": "openai",
                        "config": {"url": "http://embed.local:8080/v1"},
                    }
                },
                returns=(
                    '{"ok":true,"models":["text-embedding-3-small",'
                    '"text-embedding-3-large"]}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "provider": "huggingface",
                        "config": {"token": "hf_1aB2cD3E4fG5"},
                        "models": [
                            {"name": "BAAI/bge-base-en-v1.5"},
                            {"name": "no-such-org/missing-model"},
                        ],
                    }
                },
                returns=(
                    '{"ok":false,"models":["BAAI/bge-base-en-v1.5"],'
                    '"checks":[{"name":"BAAI/bge-base-en-v1.5","ok":true,'
                    '"status":"ok"},{"name":"no-such-org/missing-model",'
                    '"ok":false,"status":"not_found"}],'
                    '"error":"1 of 2 models failed the Hub check: '
                    'no-such-org/missing-model (not_found)"}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "provider": "gemini",
                        "config": {"api_key": "AIzaSy-9f8e7d6c5b4a"},
                    }
                },
                returns=_INTERNAL_500,
            ),
        ),
    ),
    "draft_test_cross_encoder_provider": ToolDoc(
        purpose="Test a draft cross-encoder provider before it is saved: check each named Hugging Face model on the Hub with the draft's token.",
        when=(
            "Use when you want to verify a half-filled cross-encoder "
            "provider form before creating the row; huggingface is the only "
            "kind, so the provider field may be left out. Admin only."
        ),
        returns=(
            "{ok, models, checks}: one {name, ok, status} verdict per model "
            "the draft names (status: ok, gated, not_found, bad_token, "
            "disabled, invalid_name or error), models the names that passed, "
            "and an error naming the failed ones when any fail. A draft that "
            "cannot be a row answers {ok: false, error: \"invalid draft: "
            "...\"}."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probe (an upstream the probe calls cannot even be asked)",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing or is not an object",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {"models": [{"name": "BAAI/bge-reranker-v2-m3"}]},
                },
                returns=(
                    '{"ok":true,"models":["BAAI/bge-reranker-v2-m3"],'
                    '"checks":[{"name":"BAAI/bge-reranker-v2-m3","ok":true,'
                    '"status":"ok"}]}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "models": [
                            {"name": "BAAI/bge-reranker-v2-m3"},
                            {"name": "no-such-org/missing-model"},
                        ],
                    },
                },
                returns=(
                    '{"ok":false,"models":["BAAI/bge-reranker-v2-m3"],'
                    '"checks":[{"name":"BAAI/bge-reranker-v2-m3","ok":true,'
                    '"status":"ok"},{"name":"no-such-org/missing-model",'
                    '"ok":false,"status":"not_found"}],'
                    '"error":"1 of 2 models failed the Hub check: '
                    'no-such-org/missing-model (not_found)"}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "provider": "huggingface",
                        "config": {"token": "hf_1aB2cD3E4fG5"},
                        "models": [{"name": "BAAI/bge-reranker-v2-m3"}],
                    },
                },
                returns=_INTERNAL_500,
            ),
        ),
    ),
}
