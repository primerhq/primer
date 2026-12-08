"""The models batch of the ``system`` toolset docs: the curated model-provider tools (batch 4).

The 47 tools the CRUD factory in ``primer/toolset/_system_crud.py`` builds for six entity kinds (LLM, embedding, cross-encoder, semantic-search, artifact-storage and model-profile providers: create, get, list, find, update and delete each, plus the three ``fetch_*_models`` live listings), the draft probes in ``primer/toolset/_system_probes.py`` (``check_huggingface_models``, ``test_embedding_provider``, ``test_cross_encoder_provider``), the artifact-store tools in ``primer/toolset/_system_artifact.py`` (``test_artifact_storage_provider``, ``get_active_artifact_store``, ``set_active_artifact_store``), ``list_model_profile_choices`` in ``primer/toolset/_system_model_profile_choices.py`` and ``invalidate_semantic_search_provider`` in ``primer/toolset/system.py``.

Each doc is written from the handler: the returns and the error types are what the handlers really answer. Where a generated route twin of the same operation exists (the ``*_providers__find`` tools and ``semantic_search_providers__list``), its name is in the near miss with the arg-shape difference.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_PAGE_RETURNS = (
    "a page object: {kind: \"offset\", offset, length, total, items} with offset "
    "paging (total may be null) or {kind: \"cursor\", next_cursor, items} with "
    "cursor paging (next_cursor is null on the last page); rows carry secret "
    "fields masked."
)
_PAGE_ARGS_NOTE = (
    "limit is 1 to 200 (default 20); supply offset or cursor, never both; "
    "order_by takes entries like \"id:asc\" or \"provider:desc\"."
)
_MASK_REFUSAL = (
    "a secret field a get served masked keeps its stored value when sent "
    "back unchanged, but only for the same origin (scheme, host and port): "
    "when the origin changes the mask is refused with validation-error "
    "(re-enter the secret) and nothing is stored"
)

DOCS: dict[str, ToolDoc] = {
    # ---- LLM providers -------------------------------------------------
    "create_llm_provider": ToolDoc(
        purpose=(
            "Create an LLM provider row from the full entity body: the backend "
            "kind, its connection config and the rate limits. The id is "
            "optional; an omitted one is assigned llm-provider-<hex>."
        ),
        when=(
            "Use when adding a new LLM backend the deployment can route "
            "requests to. Not for registering the models a provider serves: "
            "those are model profiles (create_model_profile) pointing at the "
            "saved row, and the row itself no longer carries a models field. "
            "Not for overwriting a stored row (use update_llm_provider). A new "
            "row is private; the config must match the provider kind, and a "
            "body that carries a secret mask a get served (a row copied under "
            "a new id) is refused and nothing is stored. A config credential "
            "field (an api_key) may hold a ``${secret:NAME}`` reference "
            "(stored as-is, served as itself on reads, resolved at build "
            "time as the row's recorded referrer); a reference the writer "
            "may not use is refused and nothing is stored. Admin role."
        ),
        returns=(
            "the stored row: id, provider (openresponses, openchat, gemini, "
            "anthropic, ollama, openrouter, claude_code, codex or "
            "antigravity), config (kind-specific, secrets masked), limits, "
            "last_probe_at, last_probe_ok, last_error."
        ),
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the entity argument is missing"),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate: a config that does not match "
                    "the provider kind, a secret mask a get served, a field "
                    "over its text cap, or a credential field naming a "
                    "secret the writer may not use; nothing is stored then"
                ),
            ),
            ToolErrorDoc(type="conflict", meaning="the id already names a stored row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "anthropic-1",
                        "provider": "anthropic",
                        "config": {"api_key": "sk-ant-api03-AbCdEfGhIjKl"},
                        "limits": {"max_concurrency": 4},
                    }
                },
                returns=(
                    '{"id": "anthropic-1", "provider": "anthropic", '
                    '"config": {"api_key": "**********IjKl"}, '
                    '"limits": {"max_concurrency": 4}, ...}'
                ),
            ),
            ToolExample(
                args={"entity": {"id": "anthropic-1", "provider": "anthropic"}},
                returns=(
                    "error validation-error: argument validation failed: "
                    "config and limits are required"
                ),
            ),
        ),
    ),
    "get_llm_provider": ToolDoc(
        purpose=(
            "Read one stored LLM provider row by id; secret fields come back "
            "masked."
        ),
        when=(
            "Use when you need the stored connection config, limits or probe "
            "state of one provider. Not for browsing (use list_llm_providers), "
            "not for a field filter (use find_llm_providers), not for the "
            "models the upstream offers right now (use "
            "fetch_llm_provider_models: the row no longer carries a models "
            "field). Admin role."
        ),
        returns=(
            "the full row: id, provider, config (secrets masked), limits, "
            "last_probe_at, last_probe_ok, last_error."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "anthropic-1"},
                returns=(
                    '{"id": "anthropic-1", "provider": "anthropic", '
                    '"config": {"api_key": "**********IjKl"}, '
                    '"limits": {"max_concurrency": 4}, ...}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: LLMProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    "list_llm_providers": ToolDoc(
        purpose="List LLM provider rows as a page object.",
        when=(
            "Use when you need to browse or page through the provider rows. "
            f"Not for one known id (use get_llm_provider) or a field filter "
            f"(use find_llm_providers). {_PAGE_ARGS_NOTE} Admin role."
        ),
        returns=_PAGE_RETURNS,
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, an order_by that names a secret "
                    "field, or a cursor that does not belong to this request"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"limit": 20, "order_by": ["id:asc"]},
                returns="a page of provider rows (secrets masked)",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "find_llm_providers": ToolDoc(
        purpose=(
            "Find LLM provider rows matching a predicate tree; same paging as "
            "list_llm_providers."
        ),
        when=(
            "Use when you need the provider rows that match field values, "
            "such as the backend kind in provider. Not for an unfiltered page "
            "(use list_llm_providers). A null predicate matches every row. "
            "The generated llm_providers__find tool runs the same query "
            "through the REST surface but wraps it in a body with a page "
            "object inside; this tool takes predicate, limit, offset, cursor "
            "and order_by at the top level. Admin role."
        ),
        returns="the same page object as list_llm_providers.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, a predicate or order_by that "
                    "names a secret field, or a bad cursor"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider"},
                        "op": "=",
                        "right": {"kind": "value", "value": "anthropic"},
                    },
                    "limit": 20,
                },
                returns="a page of the matching rows",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "update_llm_provider": ToolDoc(
        purpose=(
            "Replace a stored LLM provider row: pass id and the full entity. "
            "A full replace, not a patch."
        ),
        when=(
            "Use when overwriting a whole provider row; the body id must equal "
            "the id argument. " + _MASK_REFUSAL + ". A successful write drops "
            "the cached LLM adapter, so the next call to the provider rebuilds "
            "it from the new row. Not for adding a row (use "
            "create_llm_provider). A config credential field (an api_key) "
            "may hold a ``${secret:NAME}`` reference (stored as-is, served "
            "as itself on reads, resolved at build time as the row's "
            "recorded referrer); a reference the writer may not use is "
            "refused and nothing is stored. Admin role."
        ),
        returns="the updated row, secrets masked.",
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the id or entity argument is missing"),
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="conflict",
                meaning="the path id differs from the body id, or a concurrent write changed the row first",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate, or a served mask cannot be "
                    "restored to the stored secret, or a credential field "
                    "names a secret the writer may not use"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "anthropic-1",
                    "entity": {
                        "id": "anthropic-1",
                        "provider": "anthropic",
                        "config": {"api_key": "sk-ant-api03-ZyXwVuTsRqPn"},
                        "limits": {"max_concurrency": 8},
                    },
                },
                returns="the updated row",
            ),
            ToolExample(
                args={
                    "id": "anthropic-1",
                    "entity": {
                        "id": "anthropic-1",
                        "provider": "anthropic",
                        "config": {"api_key": "${secret:ANTHROPIC_KEY}"},
                        "limits": {"max_concurrency": 8},
                    },
                },
                returns=(
                    "the updated row, api_key served as the reference "
                    "${secret:ANTHROPIC_KEY} (not masked, not the value)"
                ),
            ),
            ToolExample(
                args={"id": "anthropic-1"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "entity is required"
                ),
            ),
        ),
    ),
    "delete_llm_provider": ToolDoc(
        purpose="Delete a stored LLM provider row by id.",
        when=(
            "Use when removing a provider row the deployment no longer routes "
            "to. The model profiles that point at it are left in place (they "
            "stop resolving until their provider_id is fixed); list them with "
            "find_model_profiles before deleting. A successful delete drops "
            "the cached LLM adapter. Admin role."
        ),
        returns="{deleted: true, id}.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"id": "anthropic-1"},
                returns='{"deleted": true, "id": "anthropic-1"}',
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: LLMProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    "fetch_llm_provider_models": ToolDoc(
        purpose=(
            "Fetch the live model list a stored LLM provider offers: it "
            "probes the upstream with the stored, unmasked config."
        ),
        when=(
            "Use when you need the model names the upstream currently offers "
            "for a stored provider, to register them as new model profiles. "
            "The probe outcome is also stamped onto the row's last_probe_at, "
            "last_probe_ok and last_error. Not for the model names already "
            "registered (the generated "
            "llm_providers__get_llm_provider_models tool lists the stored "
            "model-profile rows; the difference between the two answers is "
            "what a discovery can turn into new profiles). Not for the stored "
            "config row (use get_llm_provider). Admin role."
        ),
        returns=(
            "{models: [{name, context_length?}]}; the agent-runtime "
            "providers (claude_code, codex, antigravity) also answer a "
            "runtime object."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="provider_id is missing or empty"),
            ToolErrorDoc(
                type="provider-error",
                meaning="the upstream failed or refused the model listing",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "anthropic-1"},
                returns=(
                    '{"models": [{"name": "claude-sonnet-4-6", '
                    '"context_length": 200000}, ...]}'
                ),
            ),
            ToolExample(
                args={"provider_id": "no-such-1"},
                returns="error not-found: LLMProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    # ---- Embedding providers -------------------------------------------
    "create_embedding_provider": ToolDoc(
        purpose=(
            "Create an embedding provider row from the full entity body. The "
            "id is optional; an omitted one is assigned embedding-provider-<hex>."
        ),
        when=(
            "Use when adding a new embedding backend (huggingface, openai or "
            "gemini). Not for overwriting a stored row (use "
            "update_embedding_provider), not for a row named huggingface: "
            "that id is reserved and the platform rebuilds it from config at "
            "boot, so a create under it is refused with conflict. A new row "
            "is private; a config that does not match the provider kind, or "
            "one that carries a secret mask a get served, refuses the create "
            "and nothing is stored. Admin role."
        ),
        returns=(
            "the stored row: id, provider, models (the permitted model "
            "names), config (openai: url, api_key and flavor; gemini: "
            "api_key; huggingface: token; secrets masked), limits."
        ),
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the entity argument is missing"),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate: provider/config mismatch, no "
                    "model names, or a served mask; nothing is stored then"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a duplicate id, or the reserved id huggingface",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "hf-1",
                        "provider": "huggingface",
                        "models": [{"name": "all-MiniLM-L6-v2"}],
                        "config": {"token": "hf_A1b2C3d4E5f6G7h8"},
                        "limits": {"max_concurrency": 4},
                    }
                },
                returns=(
                    '{"id": "hf-1", "provider": "huggingface", '
                    '"models": [{"name": "all-MiniLM-L6-v2"}], '
                    '"config": {"token": "**********G7h8"}, '
                    '"limits": {"max_concurrency": 4}, ...}'
                ),
            ),
            ToolExample(
                args={"entity": {"id": "hf-1", "provider": "huggingface"}},
                returns=(
                    "error validation-error: argument validation failed: "
                    "models and config are required"
                ),
            ),
        ),
    ),
    "get_embedding_provider": ToolDoc(
        purpose=(
            "Read one stored embedding provider row by id; secret fields come "
            "back masked."
        ),
        when=(
            "Use when you need the stored config and model allowlist of one "
            "embedding provider. Not for browsing (use "
            "list_embedding_providers), not for a field filter (use "
            "find_embedding_providers), not for the live model list (use "
            "fetch_embedding_provider_models). Admin role."
        ),
        returns=(
            "the full row: id, provider, models, config (secrets masked), "
            "limits."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "hf-1"},
                returns=(
                    '{"id": "hf-1", "provider": "huggingface", '
                    '"models": [{"name": "all-MiniLM-L6-v2"}], '
                    '"config": {"token": "**********G7h8"}, ...}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: EmbeddingProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    "list_embedding_providers": ToolDoc(
        purpose="List embedding provider rows as a page object.",
        when=(
            "Use when you need to browse or page through the embedding "
            f"provider rows. Not for one known id (use get_embedding_provider) "
            f"or a field filter (use find_embedding_providers). "
            f"{_PAGE_ARGS_NOTE} Admin role."
        ),
        returns=_PAGE_RETURNS,
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, an order_by that names a secret "
                    "field, or a cursor that does not belong to this request"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"limit": 20},
                returns="a page of embedding provider rows (secrets masked)",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "find_embedding_providers": ToolDoc(
        purpose=(
            "Find embedding provider rows matching a predicate tree; same "
            "paging as list_embedding_providers."
        ),
        when=(
            "Use when you need the embedding provider rows that match field "
            "values, such as the backend kind in provider. Not for an "
            "unfiltered page (use list_embedding_providers). A null predicate "
            "matches every row. The generated embedding_providers__find tool "
            "runs the same query through the REST surface but wraps it in a "
            "body with a page object inside; this tool takes predicate, "
            "limit, offset, cursor and order_by at the top level. Admin role."
        ),
        returns="the same page object as list_embedding_providers.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, a predicate or order_by that "
                    "names a secret field, or a bad cursor"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider"},
                        "op": "=",
                        "right": {"kind": "value", "value": "huggingface"},
                    },
                    "limit": 20,
                },
                returns="a page of the matching rows",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "update_embedding_provider": ToolDoc(
        purpose=(
            "Replace a stored embedding provider row: pass id and the full "
            "entity. A full replace, not a patch."
        ),
        when=(
            "Use when overwriting a whole provider row; the body id must equal "
            "the id argument. " + _MASK_REFUSAL + ". A successful write drops "
            "the cached embedder adapter, so the next embedding call rebuilds "
            "it from the new row. Not for adding a row (use "
            "create_embedding_provider). Admin role."
        ),
        returns="the updated row, secrets masked.",
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the id or entity argument is missing"),
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="conflict",
                meaning="the path id differs from the body id, or a concurrent write changed the row first",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate, or a served mask cannot be "
                    "restored to the stored secret"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "hf-1",
                    "entity": {
                        "id": "hf-1",
                        "provider": "huggingface",
                        "models": [
                            {"name": "all-MiniLM-L6-v2"},
                            {"name": "BAAI/bge-small-en-v1.5"},
                        ],
                        "config": {"token": "hf_A1b2C3d4E5f6G7h8"},
                        "limits": {"max_concurrency": 4},
                    },
                },
                returns="the updated row",
            ),
            ToolExample(
                args={"id": "hf-1"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "entity is required"
                ),
            ),
        ),
    ),
    "delete_embedding_provider": ToolDoc(
        purpose="Delete a stored embedding provider row by id.",
        when=(
            "Use when removing an embedding provider row the deployment no "
            "longer uses. A successful delete drops the cached embedder "
            "adapter. The reserved id huggingface cannot be deleted (the "
            "platform owns the seeded Hugging Face embedder). Admin role."
        ),
        returns="{deleted: true, id}.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="forbidden",
                meaning="the reserved id huggingface cannot be deleted",
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"id": "hf-1"},
                returns='{"deleted": true, "id": "hf-1"}',
            ),
            ToolExample(
                args={"id": "huggingface"},
                returns=(
                    "error forbidden: id 'huggingface' is a reserved "
                    "embedding_provider and cannot be deleted"
                ),
            ),
        ),
    ),
    "test_embedding_provider": ToolDoc(
        purpose=(
            "Test a draft embedding provider before creating it: list the "
            "models its server offers, or check Hugging Face model names on "
            "the Hub. It stores nothing."
        ),
        when=(
            "Use when you are about to create an embedding provider and want "
            "to know whether it would work. openai lists the models the server "
            "answers on <url>/models; gemini lists the embedContent models; "
            "huggingface checks each name in models on the Hub with "
            "config.token. A draft that cannot be a provider row, or an "
            "upstream failure, is the answer {ok: false, error} (the "
            "configured secrets masked out of the error text), not a tool "
            "error. id and limits are ignored. Admin role."
        ),
        returns=(
            "{ok: true, models: [names]} for openai and gemini; {ok, models: "
            "[names that passed], checks: [{name, ok, status, detail}], "
            "error?} for huggingface (ok is false, with error naming the "
            "failed models, when one fails the Hub check); {ok: false, error} "
            "for an invalid draft or an upstream failure."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments are not the draft shape, for example models "
                    "is a bare string instead of a list of {name} rows"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "provider": "openai",
                    "config": {"url": "http://localhost:1234/v1"},
                    "models": [{"name": "text-embedding-3-small"}],
                },
                returns='{"ok": true, "models": ["text-embedding-3-small", ...]}',
            ),
            ToolExample(
                args={
                    "provider": "huggingface",
                    "config": {"token": "hf_A1b2C3d4E5f6G7h8"},
                    "models": [{"name": "BAAI/bge-small-en-v1.5"}],
                },
                returns=(
                    '{"ok": true, "models": ["BAAI/bge-small-en-v1.5"], '
                    '"checks": [{"name": "BAAI/bge-small-en-v1.5", "ok": true, '
                    '"status": "ok", ...}]}'
                ),
            ),
            ToolExample(
                args={"models": "all-MiniLM-L6-v2"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "models must be a list"
                ),
            ),
        ),
    ),
    "fetch_embedding_provider_models": ToolDoc(
        purpose=(
            "List the model names registered on a stored embedding "
            "provider, from its row."
        ),
        when=(
            "Use when you need the models this provider embeds with; they "
            "are the names registered on the row, read with no network "
            "call. For a live list from the upstream, use the generated "
            "embedding_providers__discover_embedding_models tool, fed the "
            "row's provider and config. Not for the draft stage before the "
            "row exists (use test_embedding_provider). Admin role."
        ),
        returns="{models: [names]}: the model names stored on the row's models field.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="provider_id is missing or empty"),
            ToolErrorDoc(
                type="provider-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "hf-1"},
                returns='{"models": ["all-MiniLM-L6-v2", "BAAI/bge-small-en-v1.5", ...]}',
            ),
            ToolExample(
                args={"provider_id": "no-such-1"},
                returns="error not-found: EmbeddingProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    # ---- Cross-encoder providers ----------------------------------------
    "create_cross_encoder_provider": ToolDoc(
        purpose=(
            "Create a cross-encoder reranker row from the full entity body. "
            "The id is optional; an omitted one is assigned "
            "cross-encoder-provider-<hex>."
        ),
        when=(
            "Use when adding a new reranker backend; huggingface is the only "
            "kind, and each model is {name} plus an optional max_pair_length "
            "cap. Not for overwriting a stored row (use "
            "update_cross_encoder_provider), not for a row named "
            "huggingface-ce: that id is reserved and a create under it is "
            "refused with conflict. A new row is private. Admin role."
        ),
        returns=(
            "the stored row: id, provider, models (names with optional "
            "max_pair_length), config (token, masked), limits."
        ),
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the entity argument is missing"),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate: provider is not huggingface, "
                    "no model names, or a served mask; nothing is stored then"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a duplicate id, or the reserved id huggingface-ce",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "ce-1",
                        "provider": "huggingface",
                        "models": [{"name": "BAAI/bge-reranker-v2-m3"}],
                        "config": {},
                        "limits": {"max_concurrency": 2},
                    }
                },
                returns=(
                    '{"id": "ce-1", "provider": "huggingface", '
                    '"models": [{"name": "BAAI/bge-reranker-v2-m3"}], '
                    '"limits": {"max_concurrency": 2}, ...}'
                ),
            ),
            ToolExample(
                args={"entity": {"id": "ce-1", "provider": "openai"}},
                returns=(
                    "error validation-error: argument validation failed: "
                    "provider must be huggingface"
                ),
            ),
        ),
    ),
    "get_cross_encoder_provider": ToolDoc(
        purpose=(
            "Read one stored cross-encoder provider row by id; secret fields "
            "come back masked."
        ),
        when=(
            "Use when you need the stored config and model list of one "
            "reranker provider. Not for browsing (use "
            "list_cross_encoder_providers), not for a field filter (use "
            "find_cross_encoder_providers), not for the live model list (use "
            "fetch_cross_encoder_provider_models). Admin role."
        ),
        returns=(
            "the full row: id, provider, models (names with optional "
            "max_pair_length), config (token masked), limits."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "ce-1"},
                returns=(
                    '{"id": "ce-1", "provider": "huggingface", '
                    '"models": [{"name": "BAAI/bge-reranker-v2-m3"}], ...}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: CrossEncoderProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    "list_cross_encoder_providers": ToolDoc(
        purpose="List cross-encoder provider rows as a page object.",
        when=(
            "Use when you need to browse or page through the reranker "
            f"provider rows. Not for one known id (use get_cross_encoder_provider) "
            f"or a field filter (use find_cross_encoder_providers). "
            f"{_PAGE_ARGS_NOTE} Admin role."
        ),
        returns=_PAGE_RETURNS,
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, an order_by that names a secret "
                    "field, or a cursor that does not belong to this request"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"limit": 20},
                returns="a page of cross-encoder provider rows (secrets masked)",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "find_cross_encoder_providers": ToolDoc(
        purpose=(
            "Find cross-encoder provider rows matching a predicate tree; same "
            "paging as list_cross_encoder_providers."
        ),
        when=(
            "Use when you need the reranker provider rows that match field "
            "values, such as a model name in models. Not for an unfiltered "
            "page (use list_cross_encoder_providers). A null predicate matches "
            "every row. The generated cross_encoder_providers__find tool runs "
            "the same query through the REST surface but wraps it in a body "
            "with a page object inside; this tool takes predicate, limit, "
            "offset, cursor and order_by at the top level. Admin role."
        ),
        returns="the same page object as list_cross_encoder_providers.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, a predicate or order_by that "
                    "names a secret field, or a bad cursor"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "id"},
                        "op": "=",
                        "right": {"kind": "value", "value": "ce-1"},
                    },
                    "limit": 20,
                },
                returns="a page of the matching rows",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "update_cross_encoder_provider": ToolDoc(
        purpose=(
            "Replace a stored cross-encoder provider row: pass id and the "
            "full entity. A full replace, not a patch."
        ),
        when=(
            "Use when overwriting a whole provider row; the body id must equal "
            "the id argument. " + _MASK_REFUSAL + ". A successful write drops "
            "the cached cross-encoder adapter, so the next rerank call "
            "rebuilds it from the new row. Not for adding a row (use "
            "create_cross_encoder_provider). Admin role."
        ),
        returns="the updated row, secrets masked.",
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the id or entity argument is missing"),
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="conflict",
                meaning="the path id differs from the body id, or a concurrent write changed the row first",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate, or a served mask cannot be "
                    "restored to the stored secret"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "ce-1",
                    "entity": {
                        "id": "ce-1",
                        "provider": "huggingface",
                        "models": [
                            {
                                "name": "BAAI/bge-reranker-v2-m3",
                                "max_pair_length": 512,
                            }
                        ],
                        "config": {"token": "hf_A1b2C3d4E5f6G7h8"},
                        "limits": {"max_concurrency": 2},
                    },
                },
                returns="the updated row",
            ),
            ToolExample(
                args={"id": "ce-1"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "entity is required"
                ),
            ),
        ),
    ),
    "delete_cross_encoder_provider": ToolDoc(
        purpose="Delete a stored cross-encoder provider row by id.",
        when=(
            "Use when removing a reranker provider row the deployment no "
            "longer uses. A successful delete drops the cached cross-encoder "
            "adapter. The reserved id huggingface-ce cannot be deleted (the "
            "platform owns the seeded Hugging Face reranker). Admin role."
        ),
        returns="{deleted: true, id}.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="forbidden",
                meaning="the reserved id huggingface-ce cannot be deleted",
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"id": "ce-1"},
                returns='{"deleted": true, "id": "ce-1"}',
            ),
            ToolExample(
                args={"id": "huggingface-ce"},
                returns=(
                    "error forbidden: id 'huggingface-ce' is a reserved "
                    "cross_encoder_provider and cannot be deleted"
                ),
            ),
        ),
    ),
    "test_cross_encoder_provider": ToolDoc(
        purpose=(
            "Test a draft cross-encoder reranker before creating it: check "
            "the model names on the Hugging Face Hub. It stores nothing."
        ),
        when=(
            "Use when you are about to create a cross-encoder provider and "
            "want to know whether it would work. huggingface (the only kind) "
            "checks each name in models on the Hub with config.token; a draft "
            "that cannot be a provider row, or an upstream failure, is the "
            "answer {ok: false, error} (the configured secrets masked), not a "
            "tool error. id and limits are ignored. Admin role."
        ),
        returns=(
            "{ok, models: [names that passed], checks: [{name, ok, status, "
            "detail}], error?}: ok is true when every model passes the Hub "
            "check, with error naming the ones that do not."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments are not the draft shape, for example models "
                    "is a bare string instead of a list of {name} rows"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "provider": "huggingface",
                    "config": {"token": "hf_A1b2C3d4E5f6G7h8"},
                    "models": [{"name": "BAAI/bge-reranker-v2-m3"}],
                },
                returns=(
                    '{"ok": true, "models": ["BAAI/bge-reranker-v2-m3"], '
                    '"checks": [{"name": "BAAI/bge-reranker-v2-m3", "ok": true, '
                    '"status": "ok", ...}]}'
                ),
            ),
            ToolExample(
                args={"models": "BAAI/bge-reranker-v2-m3"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "models must be a list"
                ),
            ),
        ),
    ),
    "fetch_cross_encoder_provider_models": ToolDoc(
        purpose=(
            "List the model names registered on a stored cross-encoder "
            "provider, from its row."
        ),
        when=(
            "Use when you need the models this provider reranks with; they "
            "are the names registered on the row, read with no network "
            "call (there is no live-list probe for this kind). Not for the "
            "draft stage before the row exists (use "
            "test_cross_encoder_provider). Admin role."
        ),
        returns="{models: [names]}: the model names stored on the row's models field.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="provider_id is missing or empty"),
            ToolErrorDoc(
                type="provider-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "ce-1"},
                returns='{"models": ["BAAI/bge-reranker-v2-m3", ...]}',
            ),
            ToolExample(
                args={"provider_id": "no-such-1"},
                returns="error not-found: CrossEncoderProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    # ---- Semantic-search providers --------------------------------------
    "create_semantic_search_provider": ToolDoc(
        purpose=(
            "Create a semantic-search provider row (pgvector, pgvectorscale or "
            "lance) from the full entity body. The id is optional; an omitted "
            "one is assigned semantic-search-provider-<hex>."
        ),
        when=(
            "Use when adding the backend that stores and searches the "
            "platform's vectors. Not for a row named lance or pgvector: those "
            "ids are reserved and a create under either is refused with "
            "conflict. Not for overwriting a stored row (use "
            "update_semantic_search_provider). The config must match the "
            "provider kind (a Postgres connection for the pgvector family, a "
            "path for lance); HNSW settings must be within pgvector's limits "
            "(hnsw_m 2 to 100, hnsw_ef_construction 4 to 1000 and at least "
            "twice hnsw_m, hnsw_ef_search 1 to 1000), or the create is "
            "refused. A new row is private. Admin role."
        ),
        returns=(
            "the stored row: id, provider, config (Postgres connection, "
            "distance and HNSW settings for the pgvector family; path for "
            "lance; secrets masked)."
        ),
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the entity argument is missing"),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate: provider/config mismatch, an "
                    "HNSW setting outside pgvector's limits, or a served "
                    "mask; nothing is stored then"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a duplicate id, or the reserved id lance or pgvector",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "ssp-1",
                        "provider": "pgvector",
                        "config": {
                            "hostname": "db.internal",
                            "username": "primer",
                            "password": "S3cure-Passw0rd",
                            "database": "primer",
                        },
                    }
                },
                returns=(
                    '{"id": "ssp-1", "provider": "pgvector", '
                    '"config": {"hostname": "db.internal", "username": "primer", '
                    '"password": "**********sW0r", "database": "primer", ...}}'
                ),
            ),
            ToolExample(
                args={"entity": {"id": "ssp-1", "provider": "pgvector"}},
                returns=(
                    "error validation-error: argument validation failed: "
                    "config is required"
                ),
            ),
        ),
    ),
    "get_semantic_search_provider": ToolDoc(
        purpose=(
            "Read one stored semantic-search provider row by id; secret "
            "fields come back masked."
        ),
        when=(
            "Use when you need the stored backend config of one "
            "semantic-search provider. Not for browsing (use "
            "list_semantic_search_providers), not for a field filter (use "
            "find_semantic_search_providers), not for forcing the cached "
            "adapter to rebuild (use invalidate_semantic_search_provider). "
            "Admin role."
        ),
        returns=(
            "the full row: id, provider (pgvector, pgvectorscale or lance), "
            "config (secrets masked)."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "ssp-1"},
                returns=(
                    '{"id": "ssp-1", "provider": "pgvector", '
                    '"config": {"hostname": "db.internal", "username": "primer", '
                    '"password": "**********sW0r", ...}}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: SemanticSearchProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    "list_semantic_search_providers": ToolDoc(
        purpose="List semantic-search provider rows as a page object.",
        when=(
            "Use when you need to browse or page through the semantic-search "
            f"provider rows. Not for one known id (use get_semantic_search_provider) "
            f"or a field filter (use find_semantic_search_providers). "
            f"The generated semantic_search_providers__list tool does the "
            f"same paging through the REST surface. {_PAGE_ARGS_NOTE} Admin role."
        ),
        returns=_PAGE_RETURNS,
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, an order_by that names a secret "
                    "field, or a cursor that does not belong to this request"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"limit": 20},
                returns="a page of semantic-search provider rows (secrets masked)",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "find_semantic_search_providers": ToolDoc(
        purpose=(
            "Find semantic-search provider rows matching a predicate tree; "
            "same paging as list_semantic_search_providers."
        ),
        when=(
            "Use when you need the semantic-search provider rows that match "
            "field values, such as the backend kind in provider. Not for an "
            "unfiltered page (use list_semantic_search_providers). A null "
            "predicate matches every row. The generated "
            "semantic_search_providers__find tool runs the same query through "
            "the REST surface but wraps it in a body with a page object "
            "inside; this tool takes predicate, limit, offset, cursor and "
            "order_by at the top level. Admin role."
        ),
        returns="the same page object as list_semantic_search_providers.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, a predicate or order_by that "
                    "names a secret field, or a bad cursor"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider"},
                        "op": "=",
                        "right": {"kind": "value", "value": "pgvector"},
                    },
                    "limit": 20,
                },
                returns="a page of the matching rows",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "update_semantic_search_provider": ToolDoc(
        purpose=(
            "Replace a stored semantic-search provider row: pass id and the "
            "full entity. A full replace, not a patch."
        ),
        when=(
            "Use when overwriting a whole provider row; the body id must equal "
            "the id argument. HNSW settings are re-checked against pgvector's "
            "limits and a config that does not match the provider kind is "
            "refused. " + _MASK_REFUSAL + ". A successful write drops the "
            "cached VectorStoreProvider for this row, so the next search "
            "request rebuilds the backend from the new config. Not for adding "
            "a row (use create_semantic_search_provider). Admin role."
        ),
        returns="the updated row, secrets masked.",
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the id or entity argument is missing"),
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="conflict",
                meaning="the path id differs from the body id, or a concurrent write changed the row first",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate: provider/config mismatch, an "
                    "HNSW setting outside pgvector's limits, or a served mask "
                    "that cannot be restored"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "ssp-1",
                    "entity": {
                        "id": "ssp-1",
                        "provider": "pgvector",
                        "config": {
                            "hostname": "db.internal",
                            "username": "primer",
                            "password": "S3cure-Passw0rd",
                            "database": "primer",
                            "hnsw_ef_search": 200,
                        },
                    },
                },
                returns="the updated row",
            ),
            ToolExample(
                args={"id": "ssp-1"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "entity is required"
                ),
            ),
        ),
    ),
    "delete_semantic_search_provider": ToolDoc(
        purpose="Delete a stored semantic-search provider row by id.",
        when=(
            "Use when removing a semantic-search provider row the deployment "
            "no longer uses. A successful delete drops the cached "
            "VectorStoreProvider for the row. The reserved ids lance and "
            "pgvector cannot be deleted. Admin role."
        ),
        returns="{deleted: true, id}.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="forbidden",
                meaning="the reserved id lance or pgvector cannot be deleted",
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"id": "ssp-1"},
                returns='{"deleted": true, "id": "ssp-1"}',
            ),
            ToolExample(
                args={"id": "pgvector"},
                returns=(
                    "error forbidden: id 'pgvector' is a reserved "
                    "semantic_search_provider and cannot be deleted"
                ),
            ),
        ),
    ),
    "invalidate_semantic_search_provider": ToolDoc(
        purpose=(
            "Expire the cached VectorStoreProvider adapter of one "
            "semantic-search provider row; the next search request that needs "
            "the backend rebuilds it from the stored row."
        ),
        when=(
            "Use when you have changed a provider row and need the next "
            "search request to rebuild the adapter from the new config "
            "without a restart. Safe to call even when nothing is cached (a "
            "no-op), and it does not check that the row exists. Not for "
            "changing the row (use update_semantic_search_provider). Admin role."
        ),
        returns="{invalidated: true, id}.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "ssp-1"},
                returns='{"invalidated": true, "id": "ssp-1"}',
            ),
            ToolExample(
                args={"id": ""},
                returns=(
                    "error validation-error: argument validation failed: "
                    "id must not be empty"
                ),
            ),
        ),
    ),
    # ---- Artifact-storage providers --------------------------------------
    "create_artifact_storage_provider": ToolDoc(
        purpose=(
            "Create an artifact-storage provider row (db, filesystem or s3) "
            "from the full entity body. The id is optional; an omitted one is "
            "assigned artifact-storage-provider-<hex>."
        ),
        when=(
            "Use when registering a new store for chat media bytes. The "
            "reserved artifact-storage-default row is the database fallback "
            "every artifact without a location record is read from, so it "
            "must keep provider db (a create or update that changes it is "
            "refused); to store new files elsewhere, register another "
            "provider and select it with set_active_artifact_store. An s3 "
            "row takes both access_key and secret_key, or neither to use the "
            "server's own credentials. A new filesystem root is prepared "
            "before the write, and a root no process can write to refuses "
            "the create. Not for overwriting a stored row (use "
            "update_artifact_storage_provider). Admin role."
        ),
        returns=(
            "the stored row: id, provider, config (db: nothing; filesystem: "
            "root; s3: bucket, prefix, endpoint_url, region, "
            "addressing_style, access_key and secret_key masked)."
        ),
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the entity argument is missing"),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate: provider/config mismatch, a "
                    "half S3 key pair, the default row naming another kind, "
                    "an unusable filesystem root, or a served mask; nothing "
                    "is stored then"
                ),
            ),
            ToolErrorDoc(type="conflict", meaning="the id already names a stored row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "artifact-storage-1",
                        "provider": "s3",
                        "config": {
                            "bucket": "primer-artifacts",
                            "prefix": "chat/",
                            "region": "eu-central-1",
                            "access_key": "AKIA-EXAMPLEKEY",
                            "secret_key": "wJalr-EXAMPLE-secret",
                        },
                    }
                },
                returns=(
                    '{"id": "artifact-storage-1", "provider": "s3", '
                    '"config": {"bucket": "primer-artifacts", "prefix": "chat/", '
                    '"region": "eu-central-1", "access_key": "**********EKEY", ...}}'
                ),
            ),
            ToolExample(
                args={"entity": {"id": "artifact-storage-1"}},
                returns=(
                    "error validation-error: argument validation failed: "
                    "provider is required"
                ),
            ),
        ),
    ),
    "get_artifact_storage_provider": ToolDoc(
        purpose=(
            "Read one stored artifact-storage provider row by id; secret "
            "fields come back masked."
        ),
        when=(
            "Use when you need the stored config of one artifact store. Not "
            "for browsing (use list_artifact_storage_providers), not for a "
            "field filter (use find_artifact_storage_providers), not for the "
            "store selected for new writes (use get_active_artifact_store). "
            "Admin role."
        ),
        returns=(
            "the full row: id, provider, config (secrets masked)."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "artifact-storage-1"},
                returns=(
                    '{"id": "artifact-storage-1", "provider": "s3", '
                    '"config": {"bucket": "primer-artifacts", ...}}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: ArtifactStorageProvider 'no-such-1' does not exist",
            ),
        ),
    ),
    "list_artifact_storage_providers": ToolDoc(
        purpose="List artifact-storage provider rows as a page object.",
        when=(
            "Use when you need to browse or page through the artifact-storage "
            f"provider rows. Not for one known id (use get_artifact_storage_provider) "
            f"or a field filter (use find_artifact_storage_providers). "
            f"{_PAGE_ARGS_NOTE} Admin role."
        ),
        returns=_PAGE_RETURNS,
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, an order_by that names a secret "
                    "field, or a cursor that does not belong to this request"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"limit": 20},
                returns="a page of artifact-storage provider rows (secrets masked)",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "find_artifact_storage_providers": ToolDoc(
        purpose=(
            "Find artifact-storage provider rows matching a predicate tree; "
            "same paging as list_artifact_storage_providers."
        ),
        when=(
            "Use when you need the artifact-storage provider rows that match "
            "field values, such as the backend kind in provider. Not for an "
            "unfiltered page (use list_artifact_storage_providers). A null "
            "predicate matches every row. The generated "
            "artifact_storage_providers__find tool runs the same query through "
            "the REST surface but wraps it in a body with a page object "
            "inside; this tool takes predicate, limit, offset, cursor and "
            "order_by at the top level. Admin role."
        ),
        returns="the same page object as list_artifact_storage_providers.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, a predicate or order_by that "
                    "names a secret field, or a bad cursor"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider"},
                        "op": "=",
                        "right": {"kind": "value", "value": "s3"},
                    },
                    "limit": 20,
                },
                returns="a page of the matching rows",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "update_artifact_storage_provider": ToolDoc(
        purpose=(
            "Replace a stored artifact-storage provider row: pass id and the "
            "full entity. A full replace, not a patch."
        ),
        when=(
            "Use when overwriting a whole provider row; the body id must equal "
            "the id argument. A location move is refused with conflict while "
            "the store still holds artifacts: changing the backend kind, a "
            "filesystem root, or an S3 bucket or prefix outright; an S3 "
            "endpoint or region change passes only when a store built from "
            "the new settings can read one held artifact. The reserved "
            "artifact-storage-default row must keep provider db (to store "
            "new files elsewhere, register another provider and select it "
            "with set_active_artifact_store), and an s3 row keeps its key "
            "pair whole. A successful write invalidates the cached artifact "
            "store in every process. Not for adding a row (use "
            "create_artifact_storage_provider). Admin role."
        ),
        returns="the updated row, secrets masked.",
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the id or entity argument is missing"),
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the path id differs from the body id, a concurrent "
                    "write, or a location change while the store holds "
                    "artifacts"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate: a half S3 key pair, the "
                    "default row naming another kind, an unusable new root, "
                    "or a served mask that cannot be restored"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "artifact-storage-1",
                    "entity": {
                        "id": "artifact-storage-1",
                        "provider": "s3",
                        "config": {
                            "bucket": "primer-artifacts",
                            "prefix": "chat/",
                            "region": "eu-central-2",
                            "access_key": "AKIA-EXAMPLEKEY",
                            "secret_key": "wJalr-EXAMPLE-secret",
                        },
                    },
                },
                returns="the updated row",
            ),
            ToolExample(
                args={"id": "artifact-storage-1"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "entity is required"
                ),
            ),
        ),
    ),
    "delete_artifact_storage_provider": ToolDoc(
        purpose="Delete a stored artifact-storage provider row by id.",
        when=(
            "Use when removing an artifact-storage provider row. The delete is "
            "refused with conflict while the store is the active artifact "
            "store (select another with set_active_artifact_store first) and "
            "while it still holds files (the message gives the count: the "
            "files are read from it, so it can be deleted once they are "
            "gone). The reserved artifact-storage-default row cannot be "
            "deleted. A successful delete invalidates the cached artifact "
            "store in every process. Admin role."
        ),
        returns="{deleted: true, id}.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(
                type="forbidden",
                meaning="the reserved id artifact-storage-default cannot be deleted",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the store is the active artifact store, or it still "
                    "holds files"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"id": "artifact-storage-1"},
                returns='{"deleted": true, "id": "artifact-storage-1"}',
            ),
            ToolExample(
                args={"id": "artifact-storage-default"},
                returns=(
                    "error forbidden: id 'artifact-storage-default' is a "
                    "reserved artifact_storage_provider and cannot be deleted"
                ),
            ),
        ),
    ),
    "test_artifact_storage_provider": ToolDoc(
        purpose=(
            "Test a stored artifact-storage provider with a live round trip: "
            "build the store, write a temporary object, read it back and "
            "delete it. It leaves no bytes."
        ),
        when=(
            "Use when validating a stored provider before selecting it with "
            "set_active_artifact_store. It checks what every process will "
            "find: a stored filesystem root is not re-prepared. A failure is "
            "the answer {ok: false, step, error} with the configured keys "
            "redacted, not a tool error. Admin role."
        ),
        returns=(
            "{ok: true} when the round trip succeeds; {ok: false, step, "
            "error} when it fails, with step the failing step (build, "
            "initialize, put, get or delete) and error the failure text with "
            "secrets redacted."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no provider row with that id"),
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "artifact-storage-1"},
                returns="{ok: true}",
            ),
            ToolExample(
                args={"id": ""},
                returns=(
                    "error validation-error: argument validation failed: "
                    "id must not be empty"
                ),
            ),
        ),
    ),
    "get_active_artifact_store": ToolDoc(
        purpose="Read the artifact store selected for new artifact writes.",
        when=(
            "Use when you need to know where new artifact bytes are written, "
            "before set_active_artifact_store or before deleting a provider "
            "(a delete is refused while the provider is the active store). "
            "It takes no arguments. Admin role."
        ),
        returns=(
            "{provider_id, provider}: the selected provider row's id and its "
            "backend kind (db, filesystem or s3); provider is null when the "
            "selected row no longer exists."
        ),
        errors=(
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage backend failed while reading the selection row or the provider row",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"provider_id": "artifact-storage-default", "provider": "db"}',
            ),
            ToolExample(
                args={},
                returns="error storage-error: the storage backend failed while reading the selection row",
            ),
        ),
    ),
    "set_active_artifact_store": ToolDoc(
        purpose=(
            "Probe an artifact-storage provider and select it for new "
            "artifact writes."
        ),
        when=(
            "Use when switching where new artifact bytes are written, after "
            "the provider is registered and, ideally, tested with "
            "test_artifact_storage_provider. The probe is a live round trip "
            "(up to 20 seconds), so an unknown or unusable provider is "
            "refused with the current selection unchanged, as is a provider "
            "deleted while it was checked or a selection someone else made "
            "meanwhile. Existing artifacts stay where they were written. "
            "Admin role."
        ),
        returns="{provider_id, provider}: the new selection.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "provider_id is missing, or the provider does not exist "
                    "or failed its round-trip check at a named step"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the provider was deleted while it was checked, or the "
                    "selection changed meanwhile; the current selection is "
                    "unchanged"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "artifact-storage-1"},
                returns='{"provider_id": "artifact-storage-1", "provider": "s3"}',
            ),
            ToolExample(
                args={},
                returns=(
                    "error validation-error: argument validation failed: "
                    "provider_id is required"
                ),
            ),
        ),
    ),
    # ---- Model profiles --------------------------------------------------
    "create_model_profile": ToolDoc(
        purpose=(
            "Create a model profile row: a single (provider, model) pair with "
            "its context length and API-level tunables, or an ordered "
            "aggregation of two or more stored single profiles for failover."
        ),
        when=(
            "Use when registering a model the deployment can route to, or "
            "building a failover pool over stored single profiles. kind is "
            "fixed at create: single and aggregated are not interchangeable. "
            "The same semantic checks the REST route runs run in-process "
            "before the write: provider_id must name a stored LLM provider, "
            "an aggregated row must name two or more distinct stored single "
            "profiles (not itself, no duplicates, no nesting), and "
            "config.extended only settings the provider's wire takes; a "
            "refusal stores nothing. Not for overwriting a stored profile (use "
            "update_model_profile). Admin role."
        ),
        returns=(
            "the stored row: id, kind, provider_id, model_name, "
            "context_length (single profiles), members (aggregated), "
            "strategy, failover_point, failover_on, config, description, access."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="the entity is missing",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "an unknown provider_id, an invalid member list, a "
                    "config.extended knob the provider's wire rejects, or an "
                    "over-long description; nothing is stored then"
                ),
            ),
            ToolErrorDoc(type="conflict", meaning="the id already names a stored row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "anthropic-1--claude-sonnet-4-6",
                        "description": "Sonnet with reasoning left at the vendor default.",
                        "provider_id": "anthropic-1",
                        "model_name": "claude-sonnet-4-6",
                        "context_length": 200000,
                    }
                },
                returns=(
                    '{"id": "anthropic-1--claude-sonnet-4-6", "kind": "single", '
                    '"provider_id": "anthropic-1", "model_name": "claude-sonnet-4-6", '
                    '"context_length": 200000, ...}'
                ),
            ),
            ToolExample(
                args={
                    "entity": {
                        "id": "anthropic-1--claude-sonnet-4-6",
                        "provider_id": "anthropic-1",
                        "model_name": "claude-sonnet-4-6",
                        "context_length": 200000,
                    }
                },
                returns=(
                    "error validation-error: argument validation failed: "
                    "description is required"
                ),
            ),
        ),
    ),
    "get_model_profile": ToolDoc(
        purpose="Read one stored model profile row by id.",
        when=(
            "Use when you need the full profile configuration (its provider, "
            "model, context length, members, routing and tunables). Not for "
            "browsing (use list_model_profiles), not for a field filter (use "
            "find_model_profiles), not for the ids an agent may name without "
            "admin (use list_model_profile_choices, which never returns the "
            "provider, model name, members or config). Admin role."
        ),
        returns=(
            "the full row: id, kind, provider_id, model_name, "
            "context_length, members, strategy, failover_point, failover_on, "
            "config, description, access."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no profile row with that id"),
            ToolErrorDoc(type="validation-error", meaning="the id is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"id": "anthropic-1--claude-sonnet-4-6"},
                returns=(
                    '{"id": "anthropic-1--claude-sonnet-4-6", "kind": "single", '
                    '"provider_id": "anthropic-1", "model_name": "claude-sonnet-4-6", '
                    '"context_length": 200000, ...}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: ModelProfile 'no-such-1' does not exist",
            ),
        ),
    ),
    "list_model_profiles": ToolDoc(
        purpose="List model profile rows as a page object.",
        when=(
            "Use when you need to browse or page through the profile rows "
            "(an admin view: it returns the full rows, provider included). "
            f"Not for one known id (use get_model_profile) or a field filter "
            f"(use find_model_profiles), not for the ids an agent may name "
            f"without admin (use list_model_profile_choices). "
            f"{_PAGE_ARGS_NOTE} Admin role."
        ),
        returns="a page object like the other list tools; items are the full profile rows.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, an order_by that names a secret "
                    "field, or a cursor that does not belong to this request"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"limit": 20},
                returns="a page of profile rows",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "find_model_profiles": ToolDoc(
        purpose=(
            "Find model profile rows matching a predicate tree; same paging as "
            "list_model_profiles."
        ),
        when=(
            "Use when you need the profile rows that match field values, such "
            "as the provider_id a profile draws from. Not for an unfiltered "
            "page (use list_model_profiles). A null predicate matches every "
            "row. The generated model_profiles__find tool runs the same query "
            "through the REST surface but wraps it in a body with a page "
            "object inside; this tool takes predicate, limit, offset, cursor "
            "and order_by at the top level. Admin role."
        ),
        returns="the same page object as list_model_profiles.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor supplied together, or a bad order_by direction",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "limit outside 1 to 200, a predicate or order_by that "
                    "names a secret field, or a bad cursor"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider_id"},
                        "op": "=",
                        "right": {"kind": "value", "value": "anthropic-1"},
                    },
                    "limit": 20,
                },
                returns="a page of the matching rows",
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    "update_model_profile": ToolDoc(
        purpose=(
            "Replace a stored model profile row: pass id and the full entity. "
            "A full replace, not a patch."
        ),
        when=(
            "Use when overwriting a whole profile row; the body id must equal "
            "the id argument, and the stored kind cannot change (single and "
            "aggregated are not interchangeable; an update that changes it is "
            "refused). The same semantic checks the REST route runs run first "
            "(provider must exist, members valid, config.extended accepted by "
            "the provider's wire); a refused write leaves the row unchanged. "
            "A successful write drops the profile's cached aggregated adapter "
            "(a no-op when it was never cached). Not for adding a profile "
            "(use create_model_profile). Admin role."
        ),
        returns="the updated row.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="the id or entity is missing",
            ),
            ToolErrorDoc(type="not-found", meaning="no profile row with that id"),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the path id differs from the body id, or a concurrent "
                    "write changed it first"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a kind change, an unknown provider, invalid members, a "
                    "config.extended knob the provider's wire rejects, or an "
                    "over-long description; the stored row is unchanged"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "anthropic-1--claude-sonnet-4-6",
                    "entity": {
                        "id": "anthropic-1--claude-sonnet-4-6",
                        "description": "Sonnet with reasoning left at the vendor default.",
                        "provider_id": "anthropic-1",
                        "model_name": "claude-sonnet-4-6",
                        "context_length": 200000,
                        "config": {"reasoning": "medium"},
                    },
                },
                returns="the updated row",
            ),
            ToolExample(
                args={"id": "anthropic-1--claude-sonnet-4-6"},
                returns=(
                    "error validation-error: argument validation failed: "
                    "entity is required"
                ),
            ),
        ),
    ),
    "delete_model_profile": ToolDoc(
        purpose="Delete a stored model profile row by id.",
        when=(
            "Use when removing a profile row. The delete is refused with "
            "conflict while an agent's model.profile_id names it, while an "
            "aggregated profile lists it as a member, or while a graph node "
            "references it: remove those references first. A successful "
            "delete drops the profile's cached aggregated adapter (a no-op "
            "when it was never cached). Admin role."
        ),
        returns="{deleted: true, id}.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no profile row with that id"),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "an agent, an aggregated profile or a graph node still "
                    "references it"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={"id": "anthropic-1--claude-sonnet-4-6"},
                returns='{"deleted": true, "id": "anthropic-1--claude-sonnet-4-6"}',
            ),
            ToolExample(
                args={"id": "no-such-1"},
                returns="error not-found: ModelProfile 'no-such-1' does not exist",
            ),
        ),
    ),
    "list_model_profile_choices": ToolDoc(
        purpose=(
            "List the model profiles an agent may name, sorted by id: a page "
            "of {id, description, kind, context_length}. kind is single or "
            "aggregated; context_length is the stored window in tokens, null "
            "for an aggregated profile. Never returns a profile's provider, "
            "model name, members or config."
        ),
        when=(
            "Use when you need the profile id to put in an agent's "
            "model.profile_id (create_agent, update_agent) and you are not "
            "an admin: list_model_profiles is admin-only because a profile is "
            "provider configuration, and this tool answers with the fields an "
            "agent needs to choose. Not for reading a profile's provider or "
            "config (an admin uses get_model_profile). limit is 1 to 200 "
            "(default 200); supply offset or cursor, never both; the list is "
            "sorted by id, so there is no order_by. Any signed-in user may "
            "call it."
        ),
        returns=(
            "a page object: {kind: \"offset\", offset, length, total, items} "
            "with offset paging (total may be null) or {kind: \"cursor\", "
            "next_cursor, items} with cursor paging; items are "
            "{id, description, kind, context_length}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="limit outside 1 to 200, or offset and cursor supplied together",
            ),
            ToolErrorDoc(type="storage-error", meaning="the storage backend failed"),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"kind": "offset", "offset": 0, "length": 1, "total": 1, '
                    '"items": [{"id": "lp-claude--claude-sonnet-4-6", '
                    '"description": "Claude Sonnet on the lp-claude provider", '
                    '"kind": "single", "context_length": 200000}]}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "limit must be at least 1"
                ),
            ),
        ),
    ),
    # ---- Hugging Face Hub probe ------------------------------------------
    "check_huggingface_models": ToolDoc(
        purpose=(
            "Check that Hugging Face Hub models exist and that a token can "
            "pull them. It asks the Hub once per model and stores nothing."
        ),
        when=(
            "Use when you are about to register a Hugging Face embedding or "
            "cross-encoder provider and want to confirm that each model "
            "exists and that the token can pull it. It asks the Hub (or the "
            "mirror named by HF_ENDPOINT) once per model and returns the "
            "results in the order given; a model the Hub refuses is a result, "
            "not a tool error. Not for testing the whole provider draft "
            "(test_embedding_provider and test_cross_encoder_provider probe "
            "the draft: its server for openai and gemini, the Hub for "
            "huggingface). Admin role."
        ),
        returns=(
            "{models: [{name, ok, status, detail}]} in input order; status is "
            "ok, gated, not_found, bad_token, disabled, invalid_name or "
            "error, and ok is true only for status ok."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="models is empty or lists more than 50 names",
            ),
        ),
        examples=(
            ToolExample(
                args={"models": ["BAAI/bge-small-en-v1.5", "BAAI/bge-reranker-v2-m3"]},
                returns=(
                    '{"models": [{"name": "BAAI/bge-small-en-v1.5", "ok": true, '
                    '"status": "ok", ...}, {"name": "BAAI/bge-reranker-v2-m3", '
                    '"ok": true, "status": "ok", ...}]}'
                ),
            ),
            ToolExample(
                args={"models": []},
                returns=(
                    "error validation-error: argument validation failed: "
                    "models needs at least one entry"
                ),
            ),
        ),
    ),
}

__all__ = ["DOCS"]
