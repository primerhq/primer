"""Concrete embedder adapter implementations: each subclasses
:class:`primer.int.Embedder`. ``HuggingFaceEmbedder`` requires the optional ``huggingface`` extra and is imported lazily
so importing this package never pulls the heavy ML stack.
"""

from typing import TYPE_CHECKING

from primer.embedder.gemini import GeminiEmbedder
from primer.embedder.openai import OpenAIEmbedder

if TYPE_CHECKING:
    from primer.embedder.huggingface import HuggingFaceEmbedder

__all__ = ["GeminiEmbedder", "HuggingFaceEmbedder", "OpenAIEmbedder"]


def __getattr__(name: str):
    if name == "HuggingFaceEmbedder":
        try:
            from primer.embedder.huggingface import HuggingFaceEmbedder
        except ModuleNotFoundError as exc:  # pragma: no cover - import guard
            from primer.common.optional import install_hint

            raise ModuleNotFoundError(
                "HuggingFaceEmbedder requires the optional 'huggingface' "
                f"extra; {install_hint('huggingface')}."
            ) from exc
        return HuggingFaceEmbedder
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
