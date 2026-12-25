"""Shared model-family -> query/document prompt mapping. Asymmetric-retrieval embedding models (BGE, E5,
nomic-embed-text) expect different instruction prefixes on the query side vs the document side; without the prefix
similarity scores collapse. Both adapters that serve these models consult this module so the same discipline applies.
"""

from __future__ import annotations

from collections.abc import Mapping


# Mapping of model-family substring -> (query_prompt, document_prompt). Both can be None when the family recommends no
# prefix. Match is a case-insensitive substring on the model id.
_MODEL_FAMILY_PROMPTS: list[tuple[str, str | None, str | None]] = [
    # BGE: asymmetric; only the query is prefixed (BAAI/bge-* model cards).
    ("bge", "Represent this sentence for searching relevant passages: ", None),
    # E5: symmetric prefixes; both sides need a prefix (intfloat/e5-* model cards).
    ("e5", "query: ", "passage: "),
    # nomic-embed-text: symmetric task-prefixed.
    # Source: nomic-ai/nomic-embed-text-v1* / v1.5 model card.
    ("nomic-embed-text", "search_query: ", "search_document: "),
]


def resolve_prompts_for_model(model_name: str) -> tuple[str | None, str | None]:
    """Return (query_prompt, document_prompt) for a model. Unknown families get (None, None)."""
    lower = model_name.lower()
    for needle, qp, dp in _MODEL_FAMILY_PROMPTS:
        if needle in lower:
            return qp, dp
    return None, None


def select_prompt(
    *,
    task_type: str | None,
    model_name: str,
    raw: Mapping[str, object] | None = None,
) -> str | None:
    """Pick the prompt prefix for this call. Precedence: explicit ``raw["query_prompt"]`` / ``raw["document_prompt"]``
    override family defaults. Without a ``task_type`` hint we treat the input as a document (the conservative choice).
    """
    raw_map: Mapping[str, object] = raw or {}
    if task_type == "retrieval_query":
        if "query_prompt" in raw_map:
            v = raw_map.get("query_prompt")
            return v or None  # type: ignore[return-value]
        return resolve_prompts_for_model(model_name)[0]
    # Default to document semantics for everything else. Only E5 / nomic prefix documents.
    if "document_prompt" in raw_map:
        v = raw_map.get("document_prompt")
        return v or None  # type: ignore[return-value]
    return resolve_prompts_for_model(model_name)[1]


__all__ = [
    "resolve_prompts_for_model",
    "select_prompt",
]
